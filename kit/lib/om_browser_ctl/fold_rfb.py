"""Frame the phone viewer's RFB handshake and compressed update stream."""
from __future__ import annotations

import asyncio
import math
import struct
from typing import NamedTuple

from om_browser_ui.rfb import VERSION

from .control import Refused

VNC_AUTH = b'\x02'
# Advertise a known full-colour format to the viewer. It may request its own channel order.
PIXEL_FORMAT = struct.pack('>4B3H3B3x', 32, 24, 0, 1, 255, 255, 255, 16, 8, 0)
RAW_ONLY = struct.pack('>BxHi', 2, 1, 0)
RAW, TIGHT, ZRLE = 0, 7, 16
DESKTOP_SIZE, FENCE = -223, -312
FENCE_REQUEST = 0x80000001  # request, block before
TRANSFER_TIMEOUT = 10
SCALE_TIMEOUT = 3
HQ_FIRST_TRANSFER_TIMEOUT = 30


class Quality(NamedTuple):
    size: tuple[int, int] | None
    jpeg: int
    fps: int


QUALITY = {
    'lq': Quality((270, 630), 25, 2),
    'mq': Quality((540, 1260), 45, 3),
    'hq': Quality(None, 70, 4),
}


def paced(profile):
    return profile == 'saver' or profile in QUALITY


class DesktopResized(Exception):
    pass


class ScaleUnavailable(Exception):
    pass


def protocol_error():
    return Refused('phone_display', 'The phone returned an incompatible VNC response.')


async def send(writer, data):
    writer.write(data)
    async with asyncio.timeout(TRANSFER_TIMEOUT):
        await writer.drain()


async def challenge_response(greeting, remote, viewer):
    """Negotiate VNCAuth and read the viewer's challenge response."""
    peer, upstream = remote
    client, downstream = viewer
    await send(downstream, greeting)
    version = await client.readexactly(12)
    if not VERSION.fullmatch(version) or version > greeting:
        raise protocol_error()
    await send(upstream, version)
    count = (await peer.readexactly(1))[0]
    if VNC_AUTH not in await peer.readexactly(count):
        raise Refused('phone_password', 'The phone did not offer VNC password authentication.')
    await send(downstream, b'\x01' + VNC_AUTH)
    if await client.readexactly(1) != VNC_AUTH:
        raise protocol_error()
    await send(upstream, VNC_AUTH)
    await send(downstream, await peer.readexactly(16))
    return await client.readexactly(16)


async def finish_authentication(remote, viewer, response):
    peer, upstream = remote
    client, downstream = viewer
    await send(upstream, response)
    if await peer.readexactly(4) != bytes(4):
        raise Refused('phone_password', 'The phone rejected the configured VNC password.')
    await send(downstream, bytes(4))
    await client.readexactly(1)
    await send(upstream, b'\x01')  # Shared ClientInit.


def rgb_channels(pixel_format):
    bpp, depth, big_endian, true_colour, r, g, b, *shifts = struct.unpack('>4B3H3B3x', pixel_format)
    if (bpp != 32 or depth != 24 or big_endian not in (0, 1) or true_colour != 1 or
            (r, g, b) != (255, 255, 255) or len(set(shifts)) != 3 or set(shifts) - {0, 8, 16, 24}):
        raise protocol_error()
    return tuple(3 - shift // 8 if big_endian else shift // 8 for shift in shifts)


async def scaled_dimensions(reader, writer, width, height, limit=(270, 630), minimum=2):
    # LibVNCServer acknowledges SetScale before the viewer's encodings are announced.
    # It returns the UltraVNC resize message with the per-client framebuffer dimensions.
    short, long = limit
    factor = max(minimum, math.ceil(max(width, height) / long), math.ceil(math.sqrt(width * height / (short * long))))
    if factor == 1:
        return width, height
    expected = (width // factor, height // factor)
    if min(expected) == 0:
        raise ScaleUnavailable
    try:
        async with asyncio.timeout(SCALE_TIMEOUT):
            await send(writer, struct.pack('>BB2x', 8, factor))
            reply = await reader.readexactly(6)
    except (TimeoutError, OSError, asyncio.IncompleteReadError):
        raise ScaleUnavailable from None
    if reply != struct.pack('>BxHH', 4, *expected):
        raise ScaleUnavailable
    return expected


async def request_frame(remote, viewer, width_limit, height_limit, *, profile='standard'):
    peer, upstream = remote
    client, downstream = viewer
    init = await peer.readexactly(24)
    width, height = struct.unpack_from('>HH', init)
    name_size, = struct.unpack_from('>I', init, 20)
    if not (0 < width and 0 < height and name_size <= 4096):
        raise protocol_error()
    if width > width_limit or height > height_limit:
        raise Refused(
            'phone_display',
            f'The phone screen was {width}x{height}, larger than our {width_limit}x{height_limit} viewer window.',
            reason='phone_screen_size',
        )
    await peer.readexactly(name_size)
    if profile == 'saver':
        width, height = await scaled_dimensions(peer, upstream, width, height)
    elif profile in QUALITY and QUALITY[profile].size is not None:
        width, height = await scaled_dimensions(peer, upstream, width, height, QUALITY[profile].size, minimum=1)
    name = b'phone'
    await send(downstream, struct.pack('>HH', width, height) + PIXEL_FORMAT + struct.pack('>I', len(name)) + name)

    pixel_format, preferences = PIXEL_FORMAT, None
    # TigerVNC may set a pixel format and encodings before asking for the first update.
    # Discard any focus-generated input while the viewer is starting.
    for _ in range(64):
        message = await viewer_message(client)
        kind = message[0]
        if kind == 0:
            pixel_format = message[4:]
        elif kind == 2:
            preferences = message
        elif kind == 3 and preferences is not None:
            request = struct.pack('>BB4H', 3, 0, 0, 0, width, height)
            if message != request:
                raise protocol_error()
            channels = rgb_channels(pixel_format)
            offered = tuple(value for (value,) in struct.iter_unpack('>i', preferences[4:]))
            wire = CompressedWire(width, height, width_limit, height_limit, pixel_format, offered, profile=profile)
            if paced(profile) and (not wire.fenced_start or TIGHT not in offered):
                raise ScaleUnavailable
            encodings = wire.preferences if wire.fenced_start else RAW_ONLY
            await send(upstream, bytes(4) + pixel_format + encodings + request)
            return width, height, channels, wire
        elif kind not in (4, 5):
            break
    raise protocol_error()


async def first_frame(reader, width, height):
    """Read one complete, full-screen Raw update and compose its rectangles in wire order."""
    try:
        header = await reader.readexactly(4)
        kind, count = struct.unpack('>BxH', header)
        if kind != 0 or not 0 < count <= 256:
            raise protocol_error()
        size = width * height
        covered = bytearray(size)
        pixels = bytearray(size * 4)
        total = 0
        for _ in range(count):
            x, y, w, h, encoding = struct.unpack('>4Hi', await reader.readexactly(12))
            total += w * h
            if encoding != 0 or not w or not h or x + w > width or y + h > height or total > size * 2:
                raise protocol_error()
            data = await reader.readexactly(w * h * 4)
            span = b'\x01' * w
            for row in range(h):
                pixel = (y + row) * width + x
                covered[pixel:pixel + w] = span
                pixels[4 * pixel:4 * (pixel + w)] = data[4 * row * w:4 * (row + 1) * w]
        if 0 in covered:
            raise protocol_error()
        return pixels
    except asyncio.IncompleteReadError:
        raise protocol_error() from None


def raw_update(x, y, width, height, pixels):
    return struct.pack('>BxH4Hi', 0, 1, x, y, width, height, 0) + pixels


def rgb(pixels, channels):
    result = bytearray(len(pixels) // 4 * 3)
    for offset, channel in enumerate(channels):
        result[offset::3] = pixels[channel::4]
    return result


async def viewer_message(reader):
    """Read one message without logging its key, pointer or clipboard payload."""
    kind = await reader.readexactly(1)
    async with asyncio.timeout(TRANSFER_TIMEOUT):
        return await viewer_body(reader, kind)


async def viewer_body(reader, kind):
    if kind == b'\x02':
        header = await reader.readexactly(3)
        count, = struct.unpack('>xH', header)
        if count > 256:
            raise protocol_error()
        return kind + header + await reader.readexactly(count * 4)
    if kind == b'\xf8':
        header = await reader.readexactly(8)
        if header[-1] > 64:
            raise protocol_error()
        return kind + header + await reader.readexactly(header[-1])
    sizes = {b'\x00': 19, b'\x03': 9, b'\x04': 7, b'\x05': 5, b'\x06': 7}
    if kind not in sizes:
        raise protocol_error()
    data = await reader.readexactly(sizes[kind])
    if kind == b'\x06':
        size = int.from_bytes(data[3:], 'big')
        if size > 65536:
            raise protocol_error()
        data += await reader.readexactly(size)
    return kind + data


class CompressedWire:
    """Bound the negotiated encodings and pass their bytes to TigerVNC's decoder."""

    def __init__(self, width, height, width_limit, height_limit, pixel_format, offered, *, profile='standard'):
        self.width, self.height = width, height
        self.profile = profile
        self.width_limit, self.height_limit = width_limit, height_limit
        self.pixel_format = pixel_format
        self.fenced_start = FENCE in offered and (TIGHT in offered or ZRLE in offered)
        self.encodings = tuple(encoding for encoding in (TIGHT, ZRLE, RAW, DESKTOP_SIZE)
                               if encoding == RAW or encoding in offered)
        if self.fenced_start:
            # Tight's quality and compression pseudo-encodings are independent of its pixel format.
            values = (*self.encodings, -29, -252)
            if profile == 'saver':
                # Fine quality 25 overrides the coarse value and keeps its 4:2:0 subsampling.
                values = (*self.encodings, -29, -487, -247)
            elif profile == 'sharp':
                values = (*self.encodings, -29, -442, -252)
            elif profile in QUALITY:
                choice = QUALITY[profile]
                values = (*self.encodings, -29, choice.jpeg - 512, -252 if profile == 'hq' else -247)
        else:
            values = tuple(encoding for encoding in offered if encoding in self.encodings)
        self.preferences = struct.pack('>BxH' + 'i' * len(values), 2, len(values), *values)

    async def viewer_output(self, message, upstream, *, ready):
        kind = message[0]
        if kind == 2:
            message = self.preferences
        elif kind == 0 and message[4:] != self.pixel_format:
            raise protocol_error()
        elif kind == 6 or (not ready and kind in (4, 5)):
            return
        elif kind == 248:
            raise protocol_error()
        await send(upstream, message)

    async def confirm_paint(self, viewer, upstream, nonce):
        """Fence only the local decoder. No extra round trip to the phone."""
        reader, writer = viewer
        await send(writer, struct.pack('>B3xIB', 248, FENCE_REQUEST, len(nonce)) + nonce)
        expected = struct.pack('>B3xIB', 248, 1, len(nonce)) + nonce
        pending = None
        for _ in range(64):
            message = await viewer_message(reader)
            if message == expected:
                return pending
            if message[0] == 3 and self.profile != 'standard':
                if paced(self.profile):
                    pending = message
                continue
            await self.viewer_output(message, upstream, ready=False)
        raise protocol_error()

    async def update(self, reader, downstream, *, full=False):
        """Forward one complete update and return its wire byte count and encoding names."""
        deadline = TRANSFER_TIMEOUT
        if full and self.profile == 'hq':
            # The full-size HQ picture can take over 20 seconds on the measured phone link.
            deadline = HQ_FIRST_TRANSFER_TIMEOUT
        elif full and self.profile == 'sharp':
            deadline = 20
        while True:
            # Incremental updates can legitimately wait indefinitely for their first byte.
            kind = await reader.readexactly(1)
            started = asyncio.get_running_loop().time()
            async with asyncio.timeout(deadline):
                if kind == b'\x00':
                    size, encodings = await self.framebuffer(reader, downstream, full=full)
                    return size, encodings, started
                if kind == b'\x02':
                    await send(downstream, kind)
                elif kind == b'\x03':
                    header = await reader.readexactly(7)
                    size = int.from_bytes(header[3:], 'big')
                    if size > 65536:
                        raise protocol_error()
                    await reader.readexactly(size)
                else:
                    raise protocol_error()

    async def framebuffer(self, reader, downstream, *, full):
        wire_limit = self.width_limit * self.height_limit * 8 + 65536

        async def forward(data):
            nonlocal total
            total += len(data)
            if total > wire_limit:
                raise protocol_error()
            await send(downstream, data)

        async def payload(size):
            while size:
                count = min(size, 65536)
                await forward(await reader.readexactly(count))
                size -= count

        header = await reader.readexactly(3)
        count, = struct.unpack('>xH', header)
        if count > 4096 or (full and not count):
            raise protocol_error()
        await send(downstream, b'\x00' + header)
        total = 4
        seen = set()
        coverage = bytearray(self.width * self.height) if full else None
        pixels = 0
        for _ in range(count):
            rectangle = await reader.readexactly(12)
            x, y, width, height, encoding = struct.unpack('>4Hi', rectangle)
            if encoding not in self.encodings or not width or not height:
                raise protocol_error()
            if encoding == DESKTOP_SIZE:
                if full or not (width <= self.width_limit and height <= self.height_limit):
                    raise protocol_error()
                # The fullscreen viewer can move the picture inside the same X root.
                # Reconnect with a full first frame before admitting captures or input again.
                raise DesktopResized
            if x + width > self.width or y + height > self.height:
                raise protocol_error()
            pixels += width * height
            if pixels > self.width * self.height * 2:
                raise protocol_error()
            await forward(rectangle)
            if encoding == RAW:
                await payload(width * height * 4)
                seen.add('Raw')
            elif encoding == ZRLE:
                encoded_length = await reader.readexactly(4)
                length = int.from_bytes(encoded_length, 'big')
                if not 0 < length <= self.width_limit * self.height_limit * 5:
                    raise protocol_error()
                await forward(encoded_length)
                await payload(length)
                seen.add('ZRLE')
            else:
                seen.add(await self.tight_rect(reader, forward, payload, width, height))
            if coverage is not None:
                span = b'\x01' * width
                for row in range(y, y + height):
                    offset = row * self.width + x
                    coverage[offset:offset + width] = span
        if coverage is not None and 0 in coverage:
            raise protocol_error()
        return total, tuple(sorted(seen))

    @staticmethod
    async def tight_rect(reader, forward, payload, width, height):
        prefix = bytearray()

        async def byte():
            value = await reader.readexactly(1)
            prefix.extend(value)
            return value[0]

        control = await byte() >> 4
        if control == 8:
            await forward(prefix)
            await payload(3)
            return 'Tight/fill'
        if control > 9:
            raise protocol_error()
        if control != 9:
            filter_id = await byte() if control & 4 else 0
            size = width * height * 3
            if filter_id == 1:
                colours = await byte() + 1
                prefix.extend(await reader.readexactly(colours * 3))
                size = ((width + 7) // 8 if colours <= 2 else width) * height
            elif filter_id not in (0, 2):
                raise protocol_error()
            if size < 12:
                await forward(prefix)
                await payload(size)
                return 'Tight'
        length = await byte()
        size = length & 127
        if length & 128:
            length = await byte()
            size |= (length & 127) << 7
            if length & 128:
                size |= await byte() << 14
        if not size:
            raise protocol_error()
        await forward(prefix)
        await payload(size)
        return 'Tight/JPEG' if control == 9 else 'Tight'
