"""The owner's read-only RFB surface over the existing Browser WebSocket relay."""
from __future__ import annotations

import asyncio
from collections import deque
from contextlib import suppress
from dataclasses import dataclass
import secrets
import socket
import struct
from time import time_ns

import ce_ws
from ce_browser_ui import rfb, web

from .control import Refused
from .fold_rfb import PIXEL_FORMAT, QUALITY, TRANSFER_TIMEOUT
from .phone import FOLD
from .tailnet import ping_tailnet

VERSION = b'RFB 003.008\n'
WIDTH_LIMIT = 4096
MAX_IMAGE = (1 << 22) - 1
QUIET_TIMEOUT = 120
LINK_STEP = 2
LINK_WINDOW = 300
LINK_SAMPLE_LIMIT = LINK_WINDOW // LINK_STEP


class PictureRetired(Exception):
    """The stream's captured picture stamp was superseded while the attachment stayed live."""


class LinkHistory:
    def __init__(self, clock):
        self.clock = clock
        self.started = clock()
        self.started_ms = time_ns() // 1_000_000
        self.samples = deque(maxlen=LINK_SAMPLE_LIMIT)

    def wall_ms(self, instant):
        return self.started_ms + round((instant - self.started) * 1_000)

    def snapshot(self):
        now = self.clock()
        while self.samples and self.samples[0][0] <= now - LINK_WINDOW:
            self.samples.popleft()
        return {
            'started_ms': self.started_ms,
            'observed_ms': self.wall_ms(now),
            'samples': [{'at_ms': self.wall_ms(instant), 'rtt_ms': rtt} for instant, rtt in self.samples],
        }


@dataclass(frozen=True)
class PictureStamp:
    stream: 'PhoneStream'
    phone: str
    lifetime: tuple[str | None, int]
    session: object
    scope: tuple | None
    writer: object
    attachment: object
    route: str
    source: object
    generation: object
    control_epoch: int
    size: tuple[int, int]
    geometry: int
    display: object
    token: int
    identity: tuple


def rectangle(x, y, width, height, data, *, png=False):
    size = len(data)
    if not 0 < size <= MAX_IMAGE:
        raise Refused('phone_display', 'The phone picture is too large to stream.')
    length = bytes([(size & 127) | (128 if size >= 128 else 0)])
    if size >= 128:
        length += bytes([(size >> 7 & 127) | (128 if size >= 16384 else 0)])
    if size >= 16384:
        length += bytes([size >> 14])
    return (struct.pack('>BBH4HiB', 0, 0, 1, x, y, width, height,
                        -260 if png else 7, 0xa0 if png else 0x90) + length + data)


def writer_closing(writer):
    if writer is None:
        return False
    is_closing = getattr(writer, 'is_closing', None)
    if callable(is_closing) and is_closing():
        return True
    transport = getattr(writer, 'transport', None)
    transport_closing = getattr(transport, 'is_closing', None)
    return bool(callable(transport_closing) and transport_closing())


async def relay(app, request, writer, settings, stream):
    ws = await app.upgrade(request, writer, settings)
    task = None
    server_writer = None
    relay_writer = None

    async def read_only():
        return False

    async def open_stream():
        nonlocal task, server_writer, relay_writer
        first, second = socket.socketpair()
        try:
            client = await asyncio.open_connection(sock=first)
        except BaseException:
            first.close()
            second.close()
            raise
        try:
            server = await asyncio.open_connection(sock=second)
        except BaseException:
            client[1].close()
            second.close()
            raise
        relay_writer = client[1]
        server_writer = server[1]
        stream.relay_writer = relay_writer
        task = asyncio.create_task(stream.serve(*server, egress=writer, relay_writer=relay_writer))
        return client

    if stream.egress is not None or stream.connection is not None:
        await ws.close()
        return -1

    def session_live():
        return app.sessions.socket_end_reason(stream.session) is None

    stream.egress = writer
    stream.session_live = session_live
    stream.relay_ws = ws
    counts = {'ended': None}
    try:
        counts = await rfb.relay(ws, read_only, open_stream, send_timeout=TRANSFER_TIMEOUT, admit=ws.admit,
                                 quiet_timeout=QUIET_TIMEOUT)
        if counts['ended'] == 'stream_idle' and task is not None:
            # Finish retiring the old producer before advertising the reconnect to the viewer.
            if relay_writer is not None and stream.relay_writer is relay_writer:
                stream.relay_writer = None
            if server_writer is not None and stream.connection is server_writer:
                server_writer.transport.abort()
            producer, task = task, None
            producer.cancel()
            await asyncio.gather(producer, return_exceptions=True)
    finally:
        if stream.egress is writer:
            stream.egress = None
            stream.session_live = None
            stream.relay_ws = None
        if relay_writer is not None and stream.relay_writer is relay_writer:
            stream.relay_writer = None
        if server_writer is not None and stream.connection is server_writer:
            server_writer.transport.abort()
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    if counts['ended'] == 'stream_idle':
        await ws.close(ce_ws.GOING_AWAY, 'phone stream idle')
    return -1


class PhoneStream:
    def __init__(self, view, phone, lifetime, session, scope, generation, route, size, *,
                 initial=None, display=None, replaced_stream_id=None, applied_revision=None):
        self.view, self.phone = view, phone
        self.lifetime, self.session, self.scope = lifetime, session, scope
        self.generation, self.route, self.size = generation, route, size
        self.display = display
        self.replaced_stream_id = replaced_stream_id
        self.applied_revision = applied_revision
        self.initial = None
        self.id = secrets.token_hex(8)
        self.epoch = self.picture = self.sent = self.acknowledged = None
        self.last_token = None
        self.sent_attachment = None
        self.changed = asyncio.Event()
        self.connection = None
        self.attachment = None
        self.attachment_egress = None
        self.attachment_relay = None
        self.attachment_ws = None
        self.attached = False
        self.egress = None
        self.relay_writer = None
        self.relay_ws = None
        self.session_live = None
        self.link_history = None
        self.vnc = phone.vnc if route == 'vnc' else None

    def transport_closing(self, writer=None):
        target = self.connection if writer is None else writer
        if writer_closing(target):
            return True
        if self.attachment_egress is not None and self.egress is not self.attachment_egress:
            return True
        if writer_closing(self.egress):
            return True
        if self.attachment_relay is not None and self.relay_writer is not self.attachment_relay:
            return True
        if writer_closing(self.relay_writer) or writer_closing(self.attachment_relay):
            return True
        ws = self.attachment_ws if self.attachment_ws is not None else self.relay_ws
        if ws is not None and (getattr(ws, 'closed', False) or getattr(getattr(ws, 'state', None), 'close_sent', False)):
            return True
        return False

    def wake(self):
        self.changed.set()
        self.changed = asyncio.Event()

    def retire_picture(self):
        self.epoch = self.picture = self.sent = self.acknowledged = self.sent_attachment = self.initial = None
        self.wake()

    def pause(self):
        self.generation = self.phone.generation()
        self.retire_picture()

    def publish(self, generation, epoch, initial, *, identity=None):
        picture = (identity, epoch) if identity is not None else None
        if (self.generation, self.epoch, self.picture) != (generation, epoch, picture):
            self.generation, self.epoch, self.picture = generation, epoch, picture
            self.last_token = epoch
            self.sent = self.acknowledged = self.sent_attachment = None
            self.initial = (identity, epoch, initial) if initial is not None else None
            self.wake()

    def capture_stamp(self, writer, attachment):
        picture = self.picture
        if (picture is None or self.generation is None or self.epoch is None
                or self.connection is not writer or self.attachment is not attachment):
            return None
        identity, token = picture
        if token != self.epoch or identity[1] != self.generation or identity[2] != self.size:
            return None
        return PictureStamp(
            stream=self,
            phone=self.phone.name,
            lifetime=self.lifetime,
            session=self.session,
            scope=self.scope,
            writer=writer,
            attachment=attachment,
            route=self.route,
            source=self.vnc,
            generation=self.generation,
            control_epoch=identity[0],
            size=identity[2],
            geometry=identity[3],
            display=self.display,
            token=token,
            identity=identity,
        )

    def stop(self):
        self.epoch = self.picture = self.initial = None
        self.link_history = None
        self.wake()
        if self.vnc is not None:
            self.vnc.cancel_pointer(self)
        if self.egress is not None and getattr(self.egress, 'transport', None) is not None:
            self.egress.transport.abort()
        if self.relay_writer is not None and getattr(self.relay_writer, 'transport', None) is not None:
            self.relay_writer.transport.abort()
        if self.connection is not None and getattr(self.connection, 'transport', None) is not None:
            self.connection.transport.abort()

    def mark(self, update, epoch, *, picture, release):
        names = []
        if picture:
            names.append(f'phone:{self.id}:{epoch}')
        if release:
            names.append(f'phone-release:{self.id}:{epoch}:{release}')
        if not names:
            return update
        markers = [name.encode('ascii') for name in names]
        return (update[:2] + struct.pack('>H', 1 + len(markers)) + update[4:]
                + b''.join(struct.pack('>4HiI', 0, 0, 0, 0, -307, len(name)) + name for name in markers))

    async def sample_link(self, history, address, writer, attachment):
        def check():
            self.view.check_stream(self, source=False, writer=writer, attachment=attachment)

        try:
            while True:
                check()
                started = history.clock()
                rtt = await ping_tailnet(address, before_dispatch=check)
                check()
                history.samples.append((history.clock(), rtt))
                await asyncio.sleep(max(0, LINK_STEP - (history.clock() - started)))
        except Refused:
            pass

    def link_snapshot(self):
        if (self.link_history is not None and not self.transport_closing()
                and self.session_live is not None and self.session_live()):
            return self.link_history.snapshot()
        return None

    async def serve(self, reader, writer, *, egress=None, relay_writer=None):
        if self.connection is not None:
            writer.close()
            return
        attachment = object()
        self.connection = writer
        self.attachment = attachment
        self.attachment_egress = egress
        self.attachment_relay = relay_writer
        self.attachment_ws = self.relay_ws if egress is not None and self.egress is egress else None
        frame_key = (self.phone.name, self.lifetime[0])
        if self.attached:
            if self.view.streams.get(frame_key) is self:
                self.view.frames.pop(frame_key, None)
            self.pause()
        self.attached = True
        self.sent = self.acknowledged = self.sent_attachment = None
        vnc = self.vnc
        sampler = None
        if vnc is not None:
            vnc.watch()
        try:
            self.view.check_stream(self, source=False, writer=writer, attachment=attachment)
            async with asyncio.timeout(TRANSFER_TIMEOUT):
                writer.write(VERSION)
                if await reader.readexactly(12) != VERSION:
                    return
                writer.write(b'\x01\x01')
                if await reader.readexactly(1) != b'\x01':
                    return
                writer.write(bytes(4))
                if await reader.readexactly(1) != b'\x01':
                    return
                name = b'Phone'
                writer.write(struct.pack('>HH', *self.size) + PIXEL_FORMAT +
                             struct.pack('>I', len(name)) + name)
                await writer.drain()
            if egress is not None and self.phone.name == FOLD and self.phone.spec is not None:
                self.view.check_stream(self, source=False, writer=writer, attachment=attachment)
                self.link_history = LinkHistory(asyncio.get_running_loop().time)
                sampler = asyncio.create_task(self.sample_link(self.link_history, self.phone.spec.address, writer, attachment))
            client = rfb.ClientFilter()
            client.stage = 'messages'
            paint = previous = None
            last_stamp = None
            while data := await reader.read(4096):
                client.feed(data)
                for _, message, name in client.items():
                    if name != 'FramebufferUpdateRequest':
                        continue
                    if message[1] == 0:
                        last_stamp = paint = previous = None
                    while True:
                        try:
                            update, next_paint, next_previous, current, needs_mark = await self.next_update(
                                last_stamp, paint, previous, writer, attachment
                            )
                            release = (next_paint.release if next_paint is not None
                                       and (paint is None or next_paint.release > paint.release) else 0)
                            update = self.mark(update, current.token, picture=needs_mark or current != last_stamp,
                                               release=release)
                            self.view.check_stamp(current, source=True)
                        except PictureRetired:
                            last_stamp = paint = previous = None
                            continue
                        break
                    writer.write(update)
                    if self.transport_closing(writer):
                        raise Refused('stale_view', 'Open the current Phone view.', reason='stream_disconnected')
                    last_stamp, paint, previous = current, next_paint, next_previous
                    self.sent = current.token
                    self.sent_attachment = attachment
                    async with asyncio.timeout(TRANSFER_TIMEOUT):
                        await writer.drain()
        except Refused as error:
            if error.code != 'stale_view':
                self.view.ctl.journal(op='phone.owner.stream', principal='owner_viewer',
                                      detail=self.phone.name, outcome=error.code)
        except (TimeoutError, rfb.Violation) as error:
            self.view.ctl.journal(op='phone.owner.stream', principal='owner_viewer',
                                  detail=self.phone.name, outcome=type(error).__name__)
        except (asyncio.IncompleteReadError, OSError):
            pass
        finally:
            owned = self.connection is writer and self.attachment is attachment
            if owned:
                self.link_history = None
                self.connection = None
                self.attachment = None
                self.attachment_egress = None
                self.attachment_relay = None
                self.attachment_ws = None
            if owned or self.sent_attachment is attachment:
                self.sent = self.acknowledged = self.sent_attachment = None
            if vnc is not None:
                if owned:
                    vnc.cancel_pointer(self)
                vnc.unwatch()
            writer.close()
            if sampler is not None:
                sampler.cancel()
                await asyncio.gather(sampler, return_exceptions=True)
            with suppress(OSError):
                await writer.wait_closed()

    async def next_update(self, last_stamp, paint, previous, writer, attachment):
        needs_mark = False
        while True:
            self.view.check_stream(self, source=False, writer=writer, attachment=attachment)
            changed = self.changed
            stamp = self.capture_stamp(writer, attachment)
            if stamp is None:
                last_stamp = paint = previous = None
                needs_mark = True
                await changed.wait()
                continue
            try:
                self.view.check_stamp(stamp, source=False)
            except PictureRetired:
                last_stamp = paint = previous = None
                needs_mark = True
                continue
            same_picture = stamp == last_stamp and not needs_mark
            args = (paint, previous, stamp) if same_picture else (None, None, stamp)
            read = asyncio.create_task(self.read_update(*args))
            wake = asyncio.create_task(changed.wait())
            try:
                await asyncio.wait((read, wake), return_when=asyncio.FIRST_COMPLETED)
                if not changed.is_set():
                    update, next_paint, next_previous = read.result()
                    return update, next_paint, next_previous, stamp, not same_picture
                last_stamp = paint = previous = None
                needs_mark = True
            except PictureRetired:
                last_stamp = paint = previous = None
                needs_mark = True
            finally:
                for task in (read, wake):
                    task.cancel()
                await asyncio.gather(read, wake, return_exceptions=True)

    async def read_update(self, paint, previous, stamp):
        if stamp.source is not None:
            return await self.vnc_update(paint, previous, stamp)
        update, previous = await self.adb_update(previous, stamp)
        return update, None, previous

    async def adb_update(self, previous, stamp):
        interval = 0.5 if self.phone is self.view.ctl.phone else 1
        while True:
            if previous is not None:
                await asyncio.sleep(interval)
            self.view.check_stamp(stamp, source=True)
            initial = self.initial
            if (initial is not None and initial[0] == stamp.identity and initial[1] == stamp.token
                    and self.picture == (stamp.identity, stamp.token)):
                self.initial = None
                data = initial[2]
            else:
                data, size = await self.view.capture_stream(self, interval, stamp=stamp)
                if size != stamp.size or len(data) > MAX_IMAGE:
                    self.view.retire_stream(self, stamp=stamp, geometry_changed=(size != stamp.size))
                    raise Refused('stale_view', 'The phone picture changed size.')
            if data != previous:
                return rectangle(0, 0, *stamp.size, data, png=True), data

    async def vnc_update(self, paint, previous, stamp):
        vnc = stamp.source
        previous_release = paint.release if paint is not None else 0
        while True:
            try:
                paint, rows, width, height = await vnc.stream_sample(stamp.generation, paint)
            except Refused:
                self.view.observe_source_loss(stamp)
                raise
            self.view.check_stamp(stamp, source=True)
            if (width, height) != stamp.size:
                self.view.retire_stream(self, stamp=stamp, geometry_changed=True)
                raise Refused('stale_view', 'The phone picture changed size.')
            left, top, right, bottom = 0, 0, width, height
            if previous is not None:
                changed = [i for i, (old, new) in enumerate(zip(previous, rows)) if old != new]
                if not changed and paint.release <= previous_release:
                    continue
            else:
                changed = []
            if changed:
                top, bottom = changed[0], changed[-1] + 1
                # Trim unchanged columns in eight-pixel blocks. Compare bytes without walking
                # every color value in Python for a short pointer move or a small changed label.
                bands = [x for x in range(0, width, 8)
                         if any(previous[i][3*x:3*(x+8)] != rows[i][3*x:3*(x+8)] for i in changed)]
                left, right = bands[0], min(width, bands[-1] + 8)
            preset = QUALITY.get(vnc.profile)
            quality = str(preset.jpeg) if preset is not None else '25' if vnc.profile == 'saver' else '50'
            cropped = [row[3*left:3*right] for row in rows[top:bottom]]
            data = await vnc.encode_jpeg(cropped, right - left, bottom - top, quality)
            self.view.check_stamp(stamp, source=True)
            return rectangle(left, top, right - left, bottom - top, data), paint, rows


async def ws_phone(app, request, writer, settings, session):
    if app.instance.name != 'main':
        raise web.HTTPError(404)
    view = getattr(app.facade.ctl, 'owner_phone_view', None)
    fields = request.query
    if (set(fields) != {'view', 'lifetime'} or len(fields['view']) != 1 or len(fields['lifetime']) != 1
            or not fields['lifetime'][0].isascii() or not fields['lifetime'][0].isdigit()
            or len(fields['lifetime'][0]) > 16):
        raise web.HTTPError(400)
    if view is None:
        raise web.HTTPError(409)
    try:
        tab, generation = view.view_id({'view': fields['view'][0], 'lifetime': int(fields['lifetime'][0])})
        selected = view.selections.get(tab)
        if selected is None or selected[0] != generation:
            raise Refused('stale_view', 'Open the current Phone view.')
        stream = view.streams.get((selected[1], tab))
        if stream is None or stream.session is not session or stream.egress is not None or stream.connection is not None:
            raise Refused('stale_view', 'Open the current Phone view.')
        view.check_stream(stream, source=False)
    except Refused:
        raise web.HTTPError(409) from None
    return await relay(app, request, writer, settings, stream)
