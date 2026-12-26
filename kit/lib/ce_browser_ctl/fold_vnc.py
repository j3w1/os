"""A private Xvfb/TigerVNC view of the phone via tailscaled's Unix LocalAPI."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import os
from pathlib import Path
import select
import signal
import socket
import struct
import subprocess
import tempfile

import ce_browser_launch as launch
import ce_secrets

from . import fold_rfb as rfb
from .control import Refused
from .desktop import Desktop, xwd_rgb
from .tailnet import open_tailnet

WIDTH, HEIGHT = 2560, 2560
GREETING_TIMEOUT = 5
START_TIMEOUT = 25
HQ_START_TIMEOUT = 35
SAVER_INTERVAL = 1
JPEG_ENCODER = '/usr/bin/cjpeg'


@dataclass(eq=False)
class Child:
    process: subprocess.Popen
    pidfd: int
    exit: asyncio.Future
    graceful: bool

    def alive(self):
        # A pidfd can already be readable before its exit callback gets an event-loop turn.
        if self.exit.done():
            return False
        poll = select.poll()
        poll.register(self.pidfd, select.POLLIN)
        return not poll.poll(0)

    def stop(self, *, force=False):
        if not self.exit.done():
            sig = signal.SIGTERM if self.graceful and not force else signal.SIGKILL
            try:
                signal.pidfd_send_signal(self.pidfd, sig)
            except ProcessLookupError:
                pass


@dataclass(frozen=True)
class _StartupWriter:
    writer: asyncio.StreamWriter
    check: Callable[[], None]
    defer_frame: Callable[[bytes], None] | None = None

    def write(self, data):
        self.check()
        if self.defer_frame is not None and data[0] == 3:
            self.defer_frame(data)
        else:
            self.writer.write(data)

    async def drain(self):
        await self.writer.drain()


class FoldPaint(asyncio.Event):
    """The decoded update's release watermark, and the event for its successor."""

    def __init__(self, release=0):
        super().__init__()
        self.release = release


class FoldVnc:
    def __init__(self, config, spec, broker, *, dial=open_tailnet, log=lambda _message: None, profile='standard'):
        self.spec, self.broker, self.dial, self.log = spec, broker, dial, log
        self.requested_profile = profile
        self.profile = self.view_size = None
        self.connected_profile = None
        self.timed_out_quality = None
        self.profile_notice = None
        self.runtime = Path(config.instance.runtime)
        self.desktop = Desktop(config, runner=self._desktop_command)
        self.desktop.display = self.desktop.authority = None
        self._lock = asyncio.Lock()
        self._capture_lock = asyncio.Lock()
        self._revision = object()
        self._ready = None
        self._opening = self._relay = None
        self.input_started = False
        self._xserver = self._viewer = None
        self._files = self._listener = None
        self._children = set()
        self._writers = set()
        self._upstream = None
        self.fenced = False
        self.watchers = 0
        self.urgent_update = asyncio.Event()
        self.paint = FoldPaint()
        self.pointer_release = 0
        self._sample = None
        self._pointer = None
        self._sent_pointer = False
        self._needs_neutral = False

    def generation(self):
        if (self._ready is not None and not self._relay.done() and
                self._xserver.alive() and self._viewer.alive() and
                all(not writer.is_closing() for writer in self._writers)):
            return self._ready
        return None

    def stop(self):
        """Fence admission, drop pending wire bytes and signal every exact owned child."""
        self._revision = object()
        if self._opening is not None:
            self._opening.cancel()
        self._abort()

    def _abort(self, *, cancel_relay=True):
        self._ready = None
        self._upstream = None
        self.connected_profile = None
        self.fenced = False
        self._needs_neutral |= self._sent_pointer
        self._sent_pointer = False
        self._sample = self._pointer = None
        self.paint.set()
        if cancel_relay and self._relay is not None:
            self._relay.cancel()
        if self._listener is not None:
            self._listener.close()
        for writer in self._writers:
            writer.transport.abort()
        for child in self._children:
            child.stop()

    async def reset(self):
        self.stop()
        async with self._lock:
            await self._reap()

    async def _reap(self):
        if self._relay is not None:
            await asyncio.gather(self._relay, return_exceptions=True)
        self._relay = None
        self.profile = self.view_size = None
        self.input_started = False
        if self._writers:
            await asyncio.gather(*(writer.wait_closed() for writer in self._writers), return_exceptions=True)
        if self._children:
            _, pending = await asyncio.wait([child.exit for child in self._children], timeout=2)
            if pending:
                for child in self._children:
                    child.stop(force=True)
                await asyncio.wait(pending)
        if self._files is not None:
            self._files.cleanup()
            self._files = None
        self._writers.clear()
        self.urgent_update.clear()
        self._listener = self._xserver = self._viewer = None
        self.desktop.display = self.desktop.authority = None

    async def connect(self, session, *, profile=None, before_dispatch=lambda: None) -> bool:
        revision = self._revision

        def check():
            if revision is not self._revision:
                raise self._interrupted()
            before_dispatch()

        async with self._lock:
            check()
            if self.generation() is not None:
                return True
            self._abort()
            await self._reap()
            check()
            self._opening = asyncio.create_task(self._connect_profile(session, profile, check=check))
            try:
                connected = await self._opening
                try:
                    check()
                except Refused:
                    self._abort()
                    raise
                if connected and self.generation() is None:
                    raise Refused('phone_display', 'The phone viewer closed while connecting.')
                if connected:
                    self.connected_profile = profile or self.requested_profile
                return connected
            except asyncio.CancelledError:
                self._abort()
                if revision is self._revision or asyncio.current_task().cancelling():
                    raise
                raise self._interrupted() from None
            finally:
                self._opening = None
                if self.generation() is None:
                    self._abort()
                    await self._reap()

    @staticmethod
    def _interrupted():
        return Refused('phone_interrupted', 'The phone viewer was interrupted.')

    async def _connect_profile(self, session, profile=None, *, check=lambda: None):
        check()
        profile = profile or self.requested_profile
        self.profile_notice = None
        if profile == self.timed_out_quality:
            self.profile_notice = f'Showing LQ because {profile.upper()} timed out.'
            profile = 'lq'
        if rfb.paced(profile) and not os.access(JPEG_ENCODER, os.X_OK):
            self.profile_notice = 'Showing Standard because the JPEG encoder is unavailable.'
            self.log('phone Data Saver: ' + self.profile_notice)
            profile = 'standard'
        try:
            return await self._connect(session, profile, check=check)
        except rfb.ScaleUnavailable:
            check()
            self.log('phone RFB scale unavailable. Using Standard.')
            if profile in rfb.QUALITY:
                self.profile_notice = 'Showing Standard because the phone could not negotiate the selected quality.'
            self._abort()
            await self._reap()
            return await self._connect(session, 'standard', check=check)
        except Refused as error:
            if profile not in ('mq', 'hq') or error.details.get('reason') != 'startup_timeout':
                raise
            check()
            self.timed_out_quality = profile
            # The next frame reads the current saved choice and can use the marked LQ fallback.
            return False

    async def _connect(self, session, profile, *, check):
        check()
        try:
            async with asyncio.timeout(GREETING_TIMEOUT):
                remote = await self.dial(self.spec.address, self.spec.port, before_dispatch=check)
                self._writers.add(remote[1])
                greeting = await remote[0].readexactly(12)
        except (OSError, asyncio.IncompleteReadError):
            return False
        check()
        if not rfb.VERSION.fullmatch(greeting):
            raise rfb.protocol_error()

        guarded_remote = (remote[0], _StartupWriter(remote[1], check))
        try:
            async with asyncio.timeout(HQ_START_TIMEOUT if profile == 'hq' else START_TIMEOUT):
                with os.fdopen(os.memfd_create('fold-vnc', os.MFD_CLOEXEC), 'wb', buffering=0) as password:
                    os.fchmod(password.fileno(), 0o400)
                    try:
                        viewer = await self._start_display(await self._password(session), password, check=check)
                        guarded_viewer = (viewer[0], _StartupWriter(viewer[1], check))
                        response = await rfb.challenge_response(greeting, guarded_remote, guarded_viewer)
                    finally:
                        # The viewer keeps its inherited fd until exit. Clear it as soon as
                        # the response arrives, or when startup is interrupted.
                        password.truncate(0)
                await rfb.finish_authentication(guarded_remote, guarded_viewer, response)
                width, height, channels, wire = await rfb.request_frame(
                    guarded_remote, guarded_viewer, WIDTH, HEIGHT, profile=profile,
                )
                requested = asyncio.get_running_loop().time()
                latest = pending_request = None
                if not wire.fenced_start:
                    pixels = await rfb.first_frame(remote[0], width, height)
                    await self._present(guarded_viewer[1], width, height, channels, pixels)
                    await rfb.send(guarded_remote[1], wire.preferences)
                    latest = asyncio.get_running_loop().time()
                else:
                    quality = (rfb.QUALITY[profile].jpeg if profile in rfb.QUALITY
                               else {'standard': 3, 'saver': 25, 'sharp': 70}[profile])
                    self.log(f'phone RFB start {width}x{height} bpp=32 depth=24 encodings={wire.encodings} quality={quality}')
                    first = await wire.update(remote[0], guarded_viewer[1], full=True)
                    latest = self._log_update(wire, 1, first, requested)

                    def defer_frame(message):
                        nonlocal pending_request
                        pending_request = message

                    # Standard mode can see the decoder's next request before its startup ACK. The
                    # live bridge must own that request too, so it can associate every reply with its write.
                    startup = _StartupWriter(remote[1], check, defer_frame)
                    paced_request = await wire.confirm_paint(guarded_viewer, startup, os.urandom(16))
                    pending_request = paced_request or pending_request
                    check()
                    window = await self._window()
                    check()
                    await self._capture(window)
                check()
                if not self._xserver.alive() or not self._viewer.alive():
                    raise self._interrupted()
                if self._needs_neutral:
                    # Stop aborts the old write queue. Only a fresh, authenticated connection
                    # can neutralize a prior gesture, before any new input is admitted.
                    await rfb.send(guarded_remote[1], struct.pack('>BBHH', 5, 0, 0, 0))
                    check()
                    self._needs_neutral = False
                self._relay = asyncio.create_task(self._bridge(remote, viewer, wire, latest, request=pending_request))
                self.profile = profile
                self.view_size = (width, height)
                self._ready = object()
                self._upstream = remote[1]
                self.fenced = wire.fenced_start
                self.paint = FoldPaint()
                self.pointer_release = 0
                return True
        except (OSError, asyncio.IncompleteReadError):
            raise Refused('phone_display', 'The phone viewer did not finish starting.') from None
        except TimeoutError:
            self.log('phone RFB startup timed out.')
            raise Refused('phone_display', 'The phone viewer did not finish starting in time.',
                          reason='startup_timeout') from None

    async def _password(self, session):
        try:
            reply = await self.broker.call({'operation': 'pm.fill', 'alias': 'password-manager',
                                            'account': self.spec.password_id, 'origin': self.spec.origin,
                                            'field': 'PASSWORD'}, on_behalf=session.principal.kind)
            value = reply.get('value')
        except ce_secrets.Coded:
            raise Refused('phone_password', 'The phone password could not be read from Password Manager.') from None
        if isinstance(value, str) and value and not any(c in value for c in '\0\r\n'):
            try:
                return value.encode()
            except UnicodeEncodeError:
                pass
        raise Refused('phone_password', 'The phone entry needs a VNC password.')

    def _spawn(self, argv, *, graceful=False, **kwargs):
        # Popen, pidfd acquisition and registration happen before any await, including for
        # screenshot/input helpers. An exited child stays ours until the pidfd watcher reaps it.
        loop = asyncio.get_running_loop()
        process = subprocess.Popen(argv, stdin=kwargs.pop('stdin', subprocess.DEVNULL),
                                   stdout=kwargs.pop('stdout', subprocess.DEVNULL),
                                   stderr=subprocess.DEVNULL, cwd='/', **kwargs)
        try:
            pidfd = os.pidfd_open(process.pid)
        except OSError:
            process.kill()
            process.wait()
            raise
        child = Child(process, pidfd, loop.create_future(), graceful)
        self._children.add(child)

        def exited():
            loop.remove_reader(pidfd)
            os.close(pidfd)
            child.exit.set_result(process.wait())
            self._children.remove(child)

        try:
            loop.add_reader(pidfd, exited)
        except BaseException:
            child.stop(force=True)
            exited()
            raise
        return child

    async def _command(self, argv, *, stdin=None, env=None, timeout=5):
        loop = asyncio.get_running_loop()
        local, peer = socket.socketpair()
        with local, peer:
            local.setblocking(False)
            child = self._spawn(argv, stdin=peer if stdin is not None else subprocess.DEVNULL, stdout=peer, env=env)
            peer.close()
            try:
                async with asyncio.timeout(timeout):
                    if stdin is not None:
                        await loop.sock_sendall(local, stdin)
                        local.shutdown(socket.SHUT_WR)
                    out = bytearray()
                    while chunk := await loop.sock_recv(local, 65536):
                        out.extend(chunk)
                    return await asyncio.shield(child.exit), out
            finally:
                child.stop(force=True)
                await asyncio.shield(child.exit)

    async def _start_display(self, secret, password, *, check):
        check()
        self._files = tempfile.TemporaryDirectory(prefix='fold-vnc-', dir=self.runtime)
        directory = Path(self._files.name)
        code, encoded = await self._command(['/usr/bin/vncpasswd', '-f'], stdin=secret + b'\n')
        del secret
        check()
        if code != 0 or len(encoded) != 8:
            raise Refused('phone_display', 'TigerVNC could not prepare its password file.')

        self.desktop.authority = directory / 'xauth'
        launch.write_private(self.desktop.authority, launch.xauth_entries('', os.urandom(16), socket.gethostname()))
        loop = asyncio.get_running_loop()
        local, peer = socket.socketpair()
        with local, peer:
            local.setblocking(False)
            self._xserver = self._spawn(
                ['/usr/bin/Xvfb', '-displayfd', str(peer.fileno()), '-auth', str(self.desktop.authority),
                 '-screen', '0', f'{WIDTH}x{HEIGHT}x24', '-extension', 'RANDR',
                 '-nolisten', 'tcp', '-nolisten', 'local', '-noreset', '-r'],
                graceful=True, pass_fds=(peer.fileno(),))
            peer.close()
            display = bytearray()
            while len(display) < 8:
                byte = await loop.sock_recv(local, 1)
                if byte in (b'', b'\n'):
                    break
                display.extend(byte)
        check()
        if byte != b'\n' or not display.isdigit():
            raise Refused('phone_display', 'The phone display did not start.')
        self.desktop.display = ':' + display.decode('ascii')

        path = directory / 'viewer.sock'
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            self._listener = listener
            listener.bind(str(path))
            listener.listen(1)
            listener.setblocking(False)
            if password.write(encoded) != len(encoded):
                raise Refused('phone_display', 'TigerVNC could not prepare its password file.')
            del encoded
            with open(f'/proc/self/fd/{password.fileno()}', 'rb') as viewer_password:
                fd = viewer_password.fileno()
                self._viewer = self._spawn(
                    ['/usr/bin/vncviewer', '-PasswordFile', f'/proc/self/fd/{fd}', '-SecurityTypes=VncAuth',
                     '-FullScreen=1', '-RemoteResize=0', '-ReconnectOnError=0', '-AutoSelect=0', '-FullColor=1',
                     '-PreferredEncoding=Tight', '-QualityLevel=3', '-CustomCompressLevel=1', '-CompressLevel=4',
                     '-AcceptClipboard=0', '-SendClipboard=0', str(path)],
                    env=self.desktop.env(), pass_fds=(fd,))
            stream, _ = await loop.sock_accept(listener)
            try:
                check()
                pid, uid, _ = struct.unpack('3i', stream.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                if pid != self._viewer.process.pid or uid != os.geteuid():
                    raise Refused('phone_display', 'The phone viewer socket did not belong to its viewer.')
                viewer = await asyncio.open_unix_connection(sock=stream)
            except BaseException:
                stream.close()
                raise
            self._writers.add(viewer[1])
        self._listener = None
        path.unlink()
        return viewer

    async def _present(self, downstream, width, height, channels, pixels):
        # The private display initially has a black background. First make the viewer
        # paint a scratch strip distinct from both that background and the real frame.
        # Then replace it with ONE full Raw rectangle and read back all the real pixels.
        # The server stream remains paused until this completes, so later frames cannot
        # accidentally serve as the acknowledgement for this one.
        n = min(16, width)
        real = rfb.rgb(pixels[:n * 4], channels)
        strip = bytearray(os.urandom(n * 4))
        marker = rfb.rgb(strip, channels)
        if marker == real or not any(marker):
            strip[channels[0]] = 2 if real[0] == 1 else 1
            marker = rfb.rgb(strip, channels)
        left, top = (WIDTH - width) // 2, (HEIGHT - height) // 2
        await rfb.send(downstream, rfb.raw_update(0, 0, n, 1, strip))
        downstream.check()
        window = await self._window()
        while True:
            downstream.check()
            rows = await self._capture(window)
            if rows[top][left * 3:(left + n) * 3] == marker:
                break
        await rfb.send(downstream, rfb.raw_update(0, 0, width, height, pixels))
        expected = rfb.rgb(pixels, channels)
        length = width * 3
        while True:
            downstream.check()
            rows = await self._capture(window)
            if all(rows[top + y][left * 3:left * 3 + length] == expected[y * length:(y + 1) * length]
                   for y in range(height)):
                return

    async def _window(self):
        code, windows = await self._command(
            ['/usr/bin/xdotool', 'search', '--sync', '--onlyvisible', '--pid', str(self._viewer.process.pid)],
            env=self.desktop.env())
        ids = windows.split()
        if code != 0 or len(ids) != 1 or not ids[0].isdigit():
            raise Refused('phone_display', 'The phone viewer window did not open.')
        return ids[0].decode('ascii')

    async def _capture(self, window):
        # XGetImage requires this exact drawable to remain viewable. A vanished viewer
        # cannot pass the black-frame proof by exposing the black root window.
        code, data = await self._command(['/usr/bin/xwd', '-id', window, '-nobdrs', '-silent'], env=self.desktop.env())
        if code != 0:
            raise Refused('phone_display', 'The phone display could not be read.')
        width, height, rows = xwd_rgb(data)
        if (width, height) != (WIDTH, HEIGHT):
            raise Refused(
                'phone_display',
                f'Our phone viewer window was {width}x{height}, expected {WIDTH}x{HEIGHT}.',
                reason='viewer_window_size',
            )
        return rows

    async def _desktop_command(self, argv, *, stdin=None, timeout=10, detach=False):
        generation = self.generation()
        if generation is None:
            raise Refused('phone_disconnected', 'Connect to the phone first.')
        if detach:
            raise Refused('phone_display', 'The phone display does not serve clipboard selections.')
        if argv[0] == '/usr/bin/xdotool':
            # Mark before spawning so a takeover cannot keep a display with queued X input.
            self.input_started = True
        try:
            code, out = await self._command(argv, stdin=stdin, env=self.desktop.env(), timeout=timeout)
        except OSError:
            if generation is not self.generation():
                raise self._interrupted() from None
            raise Refused('phone_display', 'The phone display command could not finish.') from None
        if generation is not self.generation():
            raise self._interrupted()
        return code, out, b''

    @property
    def viewport(self):
        if self.view_size is None or self.profile not in ('saver', 'sharp', *rfb.QUALITY):
            return None
        width, height = self.view_size
        return (WIDTH - width)//2, (HEIGHT - height)//2, width, height

    def display_points(self, points):
        viewport = self.viewport
        if viewport is None:
            return points
        left, top, _, _ = viewport
        return tuple(value + (left if i % 2 == 0 else top) for i, value in enumerate(points))

    async def screenshot(self, *, jpeg=False):
        generation = self.generation()
        if generation is None:
            raise self._interrupted()
        async with self._capture_lock:
            if self.generation() is not generation:
                raise self._interrupted()
            if jpeg:
                rows, width, height = await self.desktop.capture(region=self.viewport, offload=True)
                preset = rfb.QUALITY.get(self.profile)
                data = await self.encode_jpeg(rows, width, height, str(preset.jpeg) if preset else '25')
                result = data, width, height
            else:
                result = await self.desktop.screenshot(offload=True, region=self.viewport)
        if self.generation() is not generation:
            raise self._interrupted()
        return result

    def watch(self):
        self.watchers += 1
        self.urgent_update.set()

    @staticmethod
    def can_encode():
        return os.access(JPEG_ENCODER, os.X_OK)

    def unwatch(self):
        self.watchers -= 1
        if not self.watchers:
            self.urgent_update.clear()
            self._sample = None

    async def stream_sample(self, generation, after):
        if after is not None:
            await after.wait()
        async with self._capture_lock:
            if self.generation() is not generation:
                raise self._interrupted()
            paint = self.paint
            if self._sample is None or self._sample[0] is not paint:
                width, height = self.view_size
                region = (WIDTH - width) // 2, (HEIGHT - height) // 2, width, height
                rows, width, height = await self.desktop.capture(region=region, offload=True)
                if self.generation() is not generation:
                    raise self._interrupted()
                self._sample = (paint, rows, width, height)
            return self._sample

    async def encode_jpeg(self, rows, width, height, quality):
        ppm = f'P6\n{width} {height}\n255\n'.encode() + b''.join(rows)
        try:
            code, data = await self._command([JPEG_ENCODER, '-quality', quality], stdin=ppm)
        except OSError:
            raise Refused('phone_display', 'The phone JPEG encoder could not start.') from None
        if code or not data.startswith(b'\xff\xd8'):
            raise Refused('phone_display', 'The phone JPEG could not be encoded.')
        return data

    def cancel_pointer(self, owner=None, press_id=None):
        if (self._pointer is not None and (owner is None or self._pointer[0] is owner)
                and (press_id is None or self._pointer[1] == press_id)):
            _, _, x, y = self._pointer
            self._pointer = None
            if self._upstream is not None and not self._upstream.is_closing():
                try:
                    self._upstream.write(struct.pack('>BBHH', 5, 0, x, y))
                    self.urgent_update.set()
                except OSError:
                    self._abort()

    async def pointer(self, owner, press_id, state, x, y, check):
        check()
        held = self._pointer
        if (state == 'down' and held is not None or
                state != 'down' and (held is None or held[:2] != (owner, press_id))):
            raise Refused('stale_view', 'Start a new Phone gesture.')
        upstream = self._upstream
        if upstream is None or upstream.is_closing():
            raise self._interrupted()
        down = state != 'up'
        self._pointer = (owner, press_id, x, y) if down else None
        release = None
        try:
            self._sent_pointer = True
            upstream.write(struct.pack('>BBHH', 5, down, x, y))
            if not down:
                self.pointer_release += 1
                release = self.pointer_release
            self.urgent_update.set()
            async with asyncio.timeout(rfb.TRANSFER_TIMEOUT):
                await upstream.drain()
        except (OSError, TimeoutError):
            self.stop()
            raise self._interrupted() from None
        return release

    def _log_update(self, wire, number, update, previous):
        now = asyncio.get_running_loop().time()
        size, encodings, started = update
        self.log(f'phone RFB update={number} wire_bytes={size} interval_ms={round((now - previous)*1000)} '
                 f'size={wire.width}x{wire.height} encodings={",".join(encodings) or "empty"} '
                 f'wait_ms={round((started - previous)*1000)} transfer_ms={round((now - started)*1000)}')
        return now

    async def _bridge(self, remote, viewer, wire, latest, *, request=None):
        paced = rfb.paced(wire.profile)
        ordered = paced or (wire.profile == 'standard' and wire.fenced_start)
        pending = asyncio.Event()
        if request is not None:
            pending.set()
        replied = asyncio.Event()
        replied.set()
        last_frame = latest
        paint_ack = None
        requested_release = 0
        nonce = os.urandom(16)

        async def requests():
            nonlocal requested_release
            loop = asyncio.get_running_loop()
            while True:
                await pending.wait()
                await replied.wait()
                delay = last_frame + SAVER_INTERVAL - loop.time()
                if paced and delay > 0 and self._pointer is None and not self.urgent_update.is_set():
                    try:
                        async with asyncio.timeout(delay):
                            await self.urgent_update.wait()
                    except TimeoutError:
                        pass
                self.urgent_update.clear()
                if wire.profile in rfb.QUALITY:
                    await asyncio.sleep(max(0, last_frame + 1 / rfb.QUALITY[wire.profile].fps - loop.time()))
                message = request
                pending.clear()
                replied.clear()
                # The previous response has been drained and painted. Request a full frame after a
                # release so even an incremental reply that consumed the tap's change cannot leave
                # the fence waiting for another change. Both messages use the same upstream socket.
                release = self.pointer_release
                if release > self.paint.release:
                    message = struct.pack('>BB4H', 3, 0, 0, 0, wire.width, wire.height)
                elif paced:
                    message = message[:1] + b'\x01' + message[2:]
                requested_release = release
                await wire.viewer_output(message, remote[1], ready=True)

        async def updates():
            nonlocal last_frame, paint_ack
            number, previous = 1, latest
            while True:
                try:
                    update = await wire.update(remote[0], viewer[1])
                except rfb.DesktopResized:
                    self._ready = None
                    self.log('phone RFB desktop resized. A new first frame is required.')
                    raise EOFError from None
                except TimeoutError:
                    self._ready = None
                    if wire.profile in ('mq', 'hq'):
                        self.timed_out_quality = wire.profile
                    self.log(f'phone RFB update={number + 1} transfer timeout.')
                    raise EOFError from None
                number += 1
                previous = self._log_update(wire, number, update, previous)
                last_frame = previous
                release = requested_release if update[1] else self.paint.release
                if wire.fenced_start and (self.watchers or release > self.paint.release):
                    paint_ack = asyncio.Event()
                    await rfb.send(viewer[1], struct.pack('>B3xIB', 248, rfb.FENCE_REQUEST, len(nonce)) + nonce)
                    try:
                        async with asyncio.timeout(rfb.TRANSFER_TIMEOUT):
                            await paint_ack.wait()
                    except TimeoutError:
                        raise EOFError from None
                    finally:
                        paint_ack = None
                self.paint.set()
                self.paint = FoldPaint(release)
                replied.set()

        async def inputs():
            nonlocal request
            while True:
                try:
                    message = await rfb.viewer_message(viewer[0])
                    if (paint_ack is not None and
                            message == struct.pack('>B3xIB', 248, 1, len(nonce)) + nonce):
                        paint_ack.set()
                        continue
                    if message[0] == 3 and (ordered or wire.profile != 'standard'):
                        if ordered:
                            request = message
                            pending.set()
                        continue
                    await wire.viewer_output(message, remote[1], ready=self.generation() is not None)
                    if self.watchers and message[0] in (4, 5):
                        self.urgent_update.set()
                except TimeoutError:
                    self._ready = None
                    self.log('phone RFB viewer transfer timeout.')
                    raise EOFError from None

        try:
            async with asyncio.TaskGroup() as group:
                group.create_task(updates())
                group.create_task(inputs())
                if ordered:
                    group.create_task(requests())
        except* (EOFError, OSError):
            pass
        except* Refused:
            self.log('phone RFB stream ended with an incompatible message.')
        finally:
            self._abort(cancel_relay=False)
