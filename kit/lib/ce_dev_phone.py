"""Supervise the socket-activated Android phone and relay its private ADB socket."""
import asyncio
from contextlib import suppress
import errno
import fcntl
import hashlib
from ipaddress import IPv4Network
import json
import os
from pathlib import Path
import re
import secrets
import select
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time


TEST_NET_1 = IPv4Network((bytes((192, 0, 2, 0)), 24))  # RFC 5737
STATE = Path('/home/ce-dev-phone')
RUN = Path('/run/ce-dev-phone')
PODMAN_RUN = Path('/run/ce-dev-phone-podman')
API = '/run/ce-dev-phone-api/adb.sock'
SOURCE = Path('/usr/local/lib/ce-dev/browser/dev-phone')
BASE_DIGEST = '58e548d78c4854f032912757dc0782d7a86b9d602ffc10b2f09fb9e86731adf3'
BASE = 'docker.io/redroid/redroid@sha256:' + BASE_DIGEST
PODMAN = ('/usr/bin/podman', '--remote=false', '--root=' + str(STATE / 'store'),
          '--runroot=' + str(PODMAN_RUN / 'runroot'), '--tmpdir=' + str(PODMAN_RUN / 'tmp'),
          '--storage-driver=overlay', '--cgroup-manager=cgroupfs', '--events-backend=none')
INVOCATION_LABEL = 'ce.dev.phone.invocation'
ADB = '/usr/bin/adb'
KEYS = STATE / 'keys'
SERIAL = '127.0.0.1:5555'
DNS = '1.1.1.1'
PYTHON = '/usr/bin/python3'
IDLE_SECONDS = 30 * 60
RELAY_SECONDS = 150
LOOP_CTL_ADD = 0x4c80
ENV = {'PATH': '/usr/bin', 'TMPDIR': str(STATE / 'tmp'), 'LC_ALL': 'C'}


class PhoneError(RuntimeError):
    pass


def listener_from_systemd():
    if (os.environ.get('LISTEN_PID'), os.environ.get('LISTEN_FDS'), os.environ.get('LISTEN_FDNAMES')) != (
            str(os.getpid()), '1', 'adb'):
        raise PhoneError('missing systemd ADB listener')
    listener = socket.socket(fileno=3)
    if (listener.family != socket.AF_UNIX or listener.type != socket.SOCK_STREAM
            or not listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)
            or listener.getsockname() != API):
        listener.close()
        raise PhoneError('invalid systemd ADB listener')
    listener.set_inheritable(False)
    listener.setblocking(False)
    return listener


def private_dir(path):
    info = path.lstat()
    if (info.st_uid, info.st_gid, info.st_mode) != (0, 0, stat.S_IFDIR | 0o700):
        raise PhoneError('phone state or key directory has unsafe ownership or mode')


def private_key_file(path):
    return read_private_file(path, 'ADB key')


def read_private_file(path, purpose):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (info.st_uid, info.st_gid, info.st_mode, info.st_nlink) != (
                0, 0, stat.S_IFREG | 0o600, 1) or not 0 < info.st_size < 8192:
            raise PhoneError(purpose + ' file has unsafe ownership, mode or type')
        return stream.read(8192)


def sync_directory(path):
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def public_token(value):
    # Android's 2048-bit RSA public key is a packed 524-byte structure in base64.
    match = re.fullmatch(rb'([A-Za-z0-9+/]{699}=)(?:[ \t]+[^\r\n]+)?\n?', value)
    if match is None:
        raise PhoneError('invalid ADB public key')
    return match[1]


def provision_loop_zero(path=Path('/dev/loop-control')):
    # Android 15's APEX preallocator treats a successful ADD of minor 0 as an error.
    # A fresh dev kernel can start with zero minors. Prime minor 0 without binding it
    # to a file or changing limits. A pre-existing minor, including one in use, is left alone.
    with os.fdopen(os.open(path, os.O_RDWR | os.O_NOFOLLOW), 'r+b', buffering=0) as control:
        info = os.fstat(control.fileno())
        if not stat.S_ISCHR(info.st_mode) or info.st_rdev != os.makedev(10, 237):
            raise PhoneError('invalid APEX loop-control device')
        try:
            fcntl.ioctl(control, LOOP_CTL_ADD, 0)
        except OSError as error:
            if error.errno != errno.EEXIST:
                raise PhoneError('could not provision APEX loop minor zero') from None


async def finish_child(process):
    if process.returncode is None:
        with suppress(ProcessLookupError):
            process.terminate()
        try:
            await asyncio.wait_for(process.wait(), 3)
        except TimeoutError:
            with suppress(ProcessLookupError):
                process.kill()
            await asyncio.wait_for(process.wait(), 3)


async def adb_request(reader, writer, request):
    payload = request.encode('ascii')
    writer.write(f'{len(payload):04x}'.encode('ascii') + payload)
    await writer.drain()
    if await reader.readexactly(4) != b'OKAY':
        raise PhoneError('private ADB server refused a startup request')


async def host_request(path, request):
    """One fixed internal ADB host request, with no client autostart or ambient server."""
    async with asyncio.timeout(5):
        reader, writer = await asyncio.open_unix_connection(path)
        try:
            await adb_request(reader, writer, request)
            header = await reader.readexactly(4)
            if not re.fullmatch(rb'[\da-fA-F]{4}', header):
                raise PhoneError('invalid startup reply from private ADB server')
            return await reader.readexactly(int(header, 16))
        finally:
            writer.close()


async def android_boot_completed(path):
    async with asyncio.timeout(5):
        reader, writer = await asyncio.open_unix_connection(path)
        try:
            await adb_request(reader, writer, 'host:transport:' + SERIAL)
            await adb_request(reader, writer, 'shell:getprop sys.boot_completed')
            return (await reader.read(16)).strip() == b'1'
        finally:
            writer.close()


def probe_auth():
    """Ask adbd for an unsigned handshake inside its network namespace."""
    connect = int.from_bytes(b'CNXN', 'little')
    payload = b'host::\0'
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as peer:
        peer.settimeout(2)
        try:
            peer.connect(('127.0.0.1', 5555))
        except ConnectionRefusedError:
            return os.EX_TEMPFAIL
        peer.sendall(struct.pack('<6I', connect, 0x01000000, 4096, len(payload),
                                 sum(payload), connect ^ 0xffffffff) + payload)
        with peer.makefile('rb') as stream:
            header = stream.read(24)
            auth = int.from_bytes(b'AUTH', 'little')
            if len(header) != 24:
                return 1
            command, kind, unused, length, checksum, magic = struct.unpack('<6I', header)
            if (command, kind, unused, length, magic) != (auth, 1, 0, 20, auth ^ 0xffffffff):
                return 1
            token = stream.read(20)
            return int(len(token) != 20 or checksum not in (0, sum(token)))


class Runtime:
    def __init__(self, run, clock=time.monotonic, *, state=STATE):
        self.private = run / 'private'
        self.ready = run / 'ready'
        self.netns = self.private / 'net'
        self.receipt = state / 'android.invocation'
        self.adb_dir = self.private / 'adb'
        self.adb_socket = self.adb_dir / 'server.sock'
        self.owns_state = False
        self.owns_ready = False
        self.namespace_created = False
        self.container_name = 'ce-dev-phone-' + secrets.token_hex(16)
        self.create_requested = False
        self.children = {}
        self.child_exits = asyncio.Queue()
        self.clients = set()
        self.stop = asyncio.Event()
        self.activity = asyncio.Event()
        self.clock = clock
        self.last_activity = clock()

    def claim(self):
        self.private.mkdir(mode=0o700)
        self.owns_state = True

    async def step(self, stage, argv, *, timeout=20, accepted=(0,)):
        try:
            process = await asyncio.create_subprocess_exec(
                *argv, env=ENV, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError:
            raise PhoneError(stage + ' could not start') from None
        try:
            output, _ = await asyncio.wait_for(process.communicate(), timeout)
        except (TimeoutError, asyncio.CancelledError) as error:
            await finish_child(process)
            if isinstance(error, asyncio.CancelledError):
                raise
            raise PhoneError(stage + ' timed out') from None
        if process.returncode not in accepted:
            raise PhoneError(f'{stage} failed (exit {process.returncode})')
        return output.strip(), process.returncode

    async def start_child(self, name, argv):
        process = await asyncio.create_subprocess_exec(
            *argv, env=ENV, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.children[name] = process

        async def watch():
            code = await process.wait()
            self.child_exits.put_nowait((name, code))

        return asyncio.create_task(watch())

    async def prepare_keys(self):
        if not KEYS.exists() and not KEYS.is_symlink():
            with tempfile.TemporaryDirectory(prefix='keygen-', dir=STATE) as directory:
                pending = Path(directory) / 'keys'
                pending.mkdir(mode=0o700)
                key = pending / 'adbkey'
                await self.step('generate ADB key', (ADB, 'keygen', str(key)))
                key.chmod(0o600, follow_symlinks=False)
                key.with_suffix('.pub').chmod(0o600, follow_symlinks=False)
                await self.verify_keys(pending)
                pending.rename(KEYS)
        public = await self.verify_keys(KEYS)
        # Android shell/system can read this copy. Its root-only parent keeps it private on dev.
        mount_key = self.private / 'adbkey.pub'
        mount_key.write_bytes(public + b' ce-dev-phone\n')
        mount_key.chmod(0o444)
        return mount_key

    async def verify_keys(self, directory):
        private_dir(directory)
        key = directory / 'adbkey'
        private_key_file(key)
        public = public_token(private_key_file(key.with_suffix('.pub')))
        derived, _ = await self.step('derive ADB public key', (ADB, 'pubkey', str(key)))
        if public != public_token(derived):
            raise PhoneError('ADB private and public keys do not match')
        return public

    async def prepare_image(self):
        recipe = hashlib.sha256((SOURCE / 'Containerfile').read_bytes())
        recipe.update((SOURCE / 'prepare.py').read_bytes())
        tag = 'localhost/ce-dev-phone:' + recipe.hexdigest()
        _, missing = await self.step('check derived image', PODMAN + ('image', 'exists', tag), accepted=(0, 1))
        if missing:
            await self.step('pull pinned Android image', PODMAN + (
                'pull', '--quiet', '--platform=linux/amd64', BASE), timeout=900)
            base = await self.image_id(BASE)
            root, _ = await self.step('mount pinned image', PODMAN + ('image', 'mount', base))
            try:
                source = Path(os.fsdecode(root)).resolve(strict=True)
                if not source.is_relative_to(STATE / 'store'):
                    raise PhoneError('pinned image mount is outside the phone store')
                with tempfile.TemporaryDirectory(prefix='build-', dir=STATE / 'tmp') as context:
                    await self.step('prepare pinned image overlay', (
                        PYTHON, '-I', str(SOURCE / 'prepare.py'), str(source), context))
                    await self.step('build derived image', PODMAN + (
                        'build', '--quiet', '--pull=never', '--platform=linux/amd64', '--network=none',
                        '--layers=false', '--tag', tag, context), timeout=600)
            finally:
                await self.step('unmount pinned image', PODMAN + ('image', 'unmount', base))
        return await self.image_id(tag)

    async def image_id(self, reference):
        image, _ = await self.step('read image ID', PODMAN + ('image', 'inspect', '--format={{.Id}}', reference))
        if not re.fullmatch(rb'(?:sha256:)?[0-9a-f]{64}', image):
            raise PhoneError('invalid Podman image ID')
        return image.decode('ascii').removeprefix('sha256:')

    def record_invocation(self, name, android=None):
        with tempfile.NamedTemporaryFile(dir=self.receipt.parent, prefix='.android-', delete=False) as pending:
            path = Path(pending.name)
            try:
                pending.write(json.dumps({'name': name, 'id': android, 'podman': PODMAN}).encode('ascii'))
                pending.flush()
                os.fsync(pending.fileno())
                path.replace(self.receipt)
                sync_directory(self.receipt.parent)
            finally:
                path.unlink(missing_ok=True)

    def read_invocation(self):
        try:
            raw = read_private_file(self.receipt, 'Android invocation')
        except FileNotFoundError:
            return None
        try:
            record = json.loads(raw)
            if (not isinstance(record, dict) or set(record) != {'name', 'id', 'podman'}
                    or record['podman'] != list(PODMAN)):
                raise ValueError
            name, android = record['name'], record['id']
            if not re.fullmatch(r'ce-dev-phone-[0-9a-f]{32}', name):
                raise ValueError
            if android is not None and not re.fullmatch(r'[0-9a-f]{64}', android):
                raise PhoneError('invalid invocation container ID')
        except (TypeError, ValueError):
            raise PhoneError('invalid Android invocation receipt') from None
        return name, android

    async def container_exists(self, selector, *, external=True):
        options = ('--external',) if external else ()
        _, code = await self.step('check invocation container', PODMAN + (
            'container', 'exists', *options, selector), timeout=5, accepted=(0, 1))
        return code == 0

    async def invocation_inventory(self, name, expected):
        # List both stores so a storage enumeration failure cannot clear the receipt.
        output, _ = await self.step('list invocation storage', PODMAN + (
            'ps', '--all', '--external', '--no-trunc', '--format=json'), timeout=5)
        try:
            rows = json.loads(output)
            if not isinstance(rows, list):
                raise ValueError
            matches = []
            for row in rows:
                android, names = row['Id'], row['Names']
                if (not re.fullmatch(r'[0-9a-f]{64}', android) or not isinstance(names, list)
                        or not all(isinstance(item, str) for item in names)):
                    raise ValueError
                if name in names or android == expected:
                    matches.append(row)
            return matches
        except (KeyError, TypeError, ValueError):
            raise PhoneError('invalid Android container inventory') from None

    async def container_id(self, name, expected=None):
        if not await self.container_exists(name):
            if (expected is not None and await self.container_exists(expected)
                    or await self.invocation_inventory(name, expected)):
                raise PhoneError('invocation inventory did not match its exact lookup')
            return None
        record, code = await self.step('read invocation container', PODMAN + (
            'container', 'inspect', '--format={{.Id}} {{.Name}} {{index .Config.Labels "' + INVOCATION_LABEL + '"}}',
            name), timeout=5, accepted=(0, 125))
        if code:
            if await self.container_exists(name, external=False):
                raise PhoneError('could not read the Android invocation from Libpod')
            matches = await self.invocation_inventory(name, expected)
            # The private receipt records the random name and matching label before create.
            # In the storage-only window Podman publishes the name but no Libpod labels.
            if (len(matches) != 1 or matches[0]['Names'] != [name] or matches[0].get('State') != 'storage'
                    or matches[0].get('Command') != ['storage']
                    or expected is not None and matches[0]['Id'] != expected):
                raise PhoneError('storage-only Android invocation did not match the receipt')
            return matches[0]['Id']
        value, _, identity = record.partition(b' ')
        if not re.fullmatch(rb'[0-9a-f]{64}', value):
            raise PhoneError('invalid invocation container ID')
        if identity != f'{name} {name}'.encode('ascii'):
            raise PhoneError('invocation container name or label does not match')
        android = value.decode('ascii')
        if expected is not None and android != expected:
            raise PhoneError('invocation container ID does not match')
        return android

    async def remove_invocation(self):
        previous = self.read_invocation()
        if previous is None:
            return
        name, expected = previous
        android = await self.container_id(name, expected)
        if android is not None:
            if expected is None:
                self.record_invocation(name, android)
            await self.step('remove Android', PODMAN + ('rm', '--force', '--ignore', '--time=15', android),
                            timeout=25)
            if (await self.container_exists(android) or await self.container_exists(name)
                    or await self.invocation_inventory(name, android)):
                raise PhoneError('could not verify Android container removal')
        self.receipt.unlink()
        sync_directory(self.receipt.parent)

    def android_command(self, image, public):
        return PODMAN + (
            'create', '--name', self.container_name,
            '--label=' + INVOCATION_LABEL + '=' + self.container_name, '--pull=never', '--privileged',
            '--userns=host', '--pid=private', '--ipc=private', '--cgroupns=private', '--cgroups=split',
            '--network=ns:' + str(self.netns), '--systemd=false', '--sdnotify=ignore', '--restart=no',
            '--http-proxy=false', '--no-hosts', '--dns=none', '--log-driver=none',
            # The signed APEX's BPF loader requires this descriptor; guest writes go to a sink.
            '--volume=/dev/null:/dev/kmsg:rw,rprivate',
            '--volume=' + str(STATE / 'data') + ':/data:rprivate',
            '--volume=' + str(public) + ':/system/product/etc/security/adb_keys:ro,rprivate',
            image, 'androidboot.redroid_gpu_mode=guest', 'androidboot.redroid_width=720',
            'androidboot.redroid_height=1280', 'androidboot.redroid_dpi=320', 'androidboot.redroid_fps=30',
            'androidboot.use_memfd=1', 'androidboot.redroid_net_ndns=1', 'androidboot.redroid_net_dns1=' + DNS)

    def in_network(self, *argv):
        return ('/usr/bin/nsenter', '--net=' + str(self.netns), '--', *argv)

    def pasta_command(self):
        return ('/usr/bin/pasta', '--foreground', '--config-net', '--quiet', '--runas', '0', '--ipv4-only',
                '--ns-ifname', 'eth0', '--address', str(TEST_NET_1[2]), '--netmask', '24', '--gateway', str(TEST_NET_1[1]),
                '--no-map-gw', '--no-splice', '-t', 'none', '-u', 'none', '-T', 'none', '-U', 'none',
                '--netns', str(self.netns), '--pid', str(self.private / 'pasta.pid'))

    def adb_command(self):
        # The ordinary ADB protocol includes forwarding to arbitrary socket paths. Expose only the
        # tool's libraries, its keys and the relay socket to this server's mount namespace.
        return self.in_network(
            '/usr/bin/bwrap', '--die-with-parent', '--unshare-pid', '--unshare-ipc', '--cap-drop', 'ALL',
            '--ro-bind', '/usr', '/usr', '--symlink', 'usr/lib', '/lib', '--symlink', 'usr/lib', '/lib64',
            '--dev', '/dev', '--tmpfs', '/tmp', '--ro-bind', str(KEYS), '/adb-home/.android',
            '--bind', str(self.adb_dir), '/adb', '--setenv', 'HOME', '/adb-home', '--setenv', 'TMPDIR', '/tmp',
            '--setenv', 'ADB_LOCAL_TRANSPORT_MAX_PORT', '0', '--',
            ADB, '-L', 'localfilesystem:/adb/server.sock', 'server', 'nodaemon')

    async def boot(self):
        private_dir(STATE)
        private_dir(PODMAN_RUN)
        self.claim()
        await self.remove_invocation()
        provision_loop_zero()
        self.adb_dir.mkdir(mode=0o700)
        public = await self.prepare_keys()
        image = await self.prepare_image()

        self.netns.touch(mode=0o600, exist_ok=False)
        # This bind mount lives in the service's private mount namespace.
        await self.step('create private network namespace',
                        ('/usr/bin/unshare', '--net=' + str(self.netns), '--', '/usr/bin/true'))
        self.namespace_created = True
        await self.start_child('Pasta', self.pasta_command())
        try:
            async with asyncio.timeout(10):
                ready = self.private / 'pasta.pid'
                while not ready.exists() or not ready.read_bytes().strip():
                    await asyncio.sleep(0.1)
                if ready.read_bytes().strip() != str(self.children['Pasta'].pid).encode('ascii'):
                    raise PhoneError('Pasta readiness belongs to another process')
        except TimeoutError:
            raise PhoneError('owned Pasta process did not become ready') from None

        self.create_requested = True
        self.record_invocation(self.container_name)
        value, _ = await self.step('create Android container', self.android_command(image, public))
        if not re.fullmatch(rb'[0-9a-f]{64}', value):
            raise PhoneError('invalid create container ID')
        android = value.decode('ascii')
        self.record_invocation(self.container_name, android)
        if await self.container_id(self.container_name, android) is None:
            raise PhoneError('missing invocation container ID')
        await self.start_child('Android', PODMAN + ('start', '--attach', '--sig-proxy=false', android))
        await self.start_child('ADB', self.adb_command())
        await self.await_adb()

    async def await_adb(self):
        try:
            async with asyncio.timeout(150):
                check = self.in_network(PYTHON, '-I', __file__, '_probe_auth')
                while True:
                    _, code = await self.step('verify Android requires ADB authentication', check,
                                              accepted=(0, os.EX_TEMPFAIL))
                    if code == 0:
                        break
                    await asyncio.sleep(0.5)
                while not self.adb_socket.exists():
                    await asyncio.sleep(0.1)
                response = await host_request(self.adb_socket, 'host:connect:' + SERIAL)
                if response not in (b'connected to ' + SERIAL.encode('ascii'),
                                    b'already connected to ' + SERIAL.encode('ascii')):
                    raise PhoneError('private ADB server could not connect to Android')
                target = (SERIAL + '\tdevice').encode('ascii')
                while target not in (await host_request(self.adb_socket, 'host:devices')).splitlines():
                    await asyncio.sleep(0.25)
                while not await android_boot_completed(self.adb_socket):
                    await asyncio.sleep(0.5)
        except (TimeoutError, OSError, asyncio.IncompleteReadError):
            raise PhoneError('secure ADB did not become ready') from None

    def idle_remaining(self):
        return max(0, IDLE_SECONDS - (self.clock() - self.last_activity))

    async def copy(self, source, target, *, from_client):
        while data := await source.read(65536):
            target.write(data)
            if from_client:
                self.last_activity = self.clock()
                self.activity.set()
            await target.drain()
        target.write_eof()

    async def client(self, reader, writer):
        if len(self.clients) >= 64:
            writer.close()
            return
        task = asyncio.current_task()
        self.clients.add(task)
        loop = asyncio.get_running_loop()
        backend_writer = None

        def disconnect():
            loop.remove_reader(watch.fileno())
            if backend_writer is not None:
                backend_writer.transport.abort()
            task.cancel()

        try:
            with select.epoll() as watch:
                # A full close must wake the relay even while a forward drain is blocked.
                watch.register(writer.get_extra_info('socket').fileno(), select.EPOLLHUP)
                loop.add_reader(watch.fileno(), disconnect)
                try:
                    async with asyncio.timeout(RELAY_SECONDS):
                        backend_reader, backend_writer = await asyncio.open_unix_connection(self.adb_socket)
                        try:
                            async with asyncio.TaskGroup() as copies:
                                copies.create_task(self.copy(reader, backend_writer, from_client=True))
                                copies.create_task(self.copy(backend_reader, writer, from_client=False))
                        except* (OSError, RuntimeError):
                            pass
                finally:
                    loop.remove_reader(watch.fileno())
        except (OSError, TimeoutError):
            pass
        finally:
            if backend_writer is not None:
                backend_writer.transport.abort()
            writer.transport.abort()
            self.clients.remove(task)

    async def relay(self, listener):
        server = await asyncio.start_unix_server(self.client, sock=listener, cleanup_socket=False,
                                                 start_serving=False)
        try:
            await server.start_serving()
            self.last_activity = self.clock()
            while delay := self.idle_remaining():
                self.activity.clear()
                with suppress(TimeoutError):
                    await asyncio.wait_for(self.activity.wait(), delay)
        finally:
            server.close()
            server.abort_clients()
            await server.wait_closed()

    async def cleanup(self):
        if not self.owns_state:
            return
        failure = None
        try:
            if self.create_requested:
                await self.remove_invocation()
        except (PhoneError, OSError) as error:
            failure = error
        results = await asyncio.gather(
            *(finish_child(process) for process in self.children.values()), return_exceptions=True)
        for name, result in zip(self.children, results):
            if isinstance(result, BaseException):
                failure = failure or PhoneError('could not stop owned ' + name + ' child')
        if self.namespace_created or self.netns.is_mount():
            try:
                await self.step('unmount network namespace', ('/usr/bin/umount', '--', str(self.netns)), timeout=5)
            except (PhoneError, OSError) as error:
                failure = failure or error
        if failure is not None:
            raise failure

    async def serve(self, listener):
        stop = asyncio.create_task(self.stop.wait())
        child = asyncio.create_task(self.child_exits.get())
        active = asyncio.create_task(self.boot())
        try:
            for serving in (False, True):
                done, _ = await asyncio.wait((active, stop, child), return_when=asyncio.FIRST_COMPLETED)
                if stop in done:
                    return
                if child in done:
                    name, code = child.result()
                    raise PhoneError(f'{name} child exited (exit {code})')
                active.result()
                if not serving:
                    self.ready.touch(mode=0o644, exist_ok=False)
                    self.owns_ready = True
                    self.ready.chmod(0o644)
                    active = asyncio.create_task(self.relay(listener))
        finally:
            if self.owns_ready:
                self.ready.unlink(missing_ok=True)
            tasks = (active, child, stop, *self.clients)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            try:
                async with asyncio.timeout(40):
                    await self.cleanup()
            except TimeoutError:
                raise PhoneError('phone cleanup exceeded its stop deadline') from None


async def main():
    runtime = Runtime(RUN)
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, runtime.stop.set)
    loop.add_signal_handler(signal.SIGINT, runtime.stop.set)
    with listener_from_systemd() as listener:
        await runtime.serve(listener)


if __name__ == '__main__':
    if sys.argv[1:] == ['_probe_auth']:
        try:
            sys.exit(probe_auth())
        except OSError:
            sys.exit(1)
    if sys.argv[1:] or os.geteuid() != 0:
        sys.exit('OS Phone: this program requires its root systemd service')
    try:
        asyncio.run(main())
    except PhoneError as error:
        sys.exit('OS Phone: ' + str(error))
    except (OSError, TimeoutError, ValueError):
        sys.exit('OS Phone: startup or cleanup failed')
