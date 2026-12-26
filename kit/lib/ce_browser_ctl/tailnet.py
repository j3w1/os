"""Open TCP streams through tailscaled's Unix LocalAPI socket."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from ipaddress import IPv4Address, IPv4Network
import json
from pathlib import Path
import re


_TAILNET = IPv4Network('100.64.0.0/10')
_SOCKET = Path('/run/tailscale/tailscaled.sock')
_HEADER_LIMIT = 8192
_HEAD_END = b'\r\n\r\n'
_TOKEN = re.compile(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_FIELD_VALUE = re.compile(rb'[\t\x20-\x7e\x80-\xff]*')
_STATUS_LINE = re.compile(rb'HTTP/1\.1 ([1-5][0-9]{2}) [\t\x20-\x7e\x80-\xff]*')
_ERROR_LENGTH = re.compile(rb'content-length:[ \t]*([0-9]{1,3})[ \t]*', re.IGNORECASE)


class TailnetDialTimeout(TimeoutError):
    """The local daemon reported a timeout dialing the exact TCP target."""


class TailnetTargetRefused(ConnectionRefusedError):
    """The local daemon reached the requested TCP target and got a refusal."""


async def _check_upgrade(head: bytes, reader: asyncio.StreamReader, target: bytes) -> None:
    status, *fields = head[:-len(_HEAD_END)].split(b'\r\n')
    match = _STATUS_LINE.fullmatch(status)
    if match is None:
        raise OSError('Invalid Tailnet dial response status')
    if match[1] != b'101':
        # The local daemon returns the TCP dial failure in a short HTTP 502 body.
        # Recognize only the cause, and keep the body itself out of errors and logs.
        lengths = [length for field in fields if (length := _ERROR_LENGTH.fullmatch(field))]
        if match[1] == b'502' and len(lengths) == 1:
            try:
                body = await reader.readexactly(int(lengths[0][1]))
            except asyncio.IncompleteReadError:
                body = b''
            dial = b'dial tcp ' + target + b': '
            for line in body.splitlines():
                _, _, cause = line.partition(dial)
                if cause == b'connect: connection refused':
                    raise TailnetTargetRefused('Tailnet target refused the TCP connection.')
                if cause in (b'i/o timeout', b'context deadline exceeded'):
                    raise TailnetDialTimeout('Tailnet target did not answer in time.')
        raise OSError(f'Tailnet dial refused (HTTP {match[1].decode("ascii")})')

    headers: dict[bytes, list[bytes]] = {}
    for field in fields:
        name, sep, value = field.partition(b':')
        if not sep or not _TOKEN.fullmatch(name) or not _FIELD_VALUE.fullmatch(value):
            raise OSError('Invalid Tailnet dial response header')
        headers.setdefault(name.lower(), []).append(value.strip(b' \t').lower())

    connection = b','.join(headers.get(b'connection', [])).split(b',')
    options = [value.strip(b' \t') for value in connection if value.strip(b' \t')]
    if (b'upgrade' not in options or any(not _TOKEN.fullmatch(option) for option in options)
            or headers.get(b'upgrade') != [b'ts-dial']
            or headers.keys() & {b'dial-self', b'content-length', b'transfer-encoding'}):
        raise OSError('Invalid Tailnet dial upgrade')


async def open_tailnet(
    address: str, port: int, *, path: Path = _SOCKET, timeout: float = 5,
    before_dispatch: Callable[[], None] | None = None,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Open a Tailnet TCP stream and check authority after the local socket connects."""
    try:
        if not isinstance(address, str):
            raise ValueError
        host = IPv4Address(address)
    except ValueError:
        raise OSError('Tailnet dial requires a numeric IPv4 address') from None
    if host not in _TAILNET:
        raise OSError('Tailnet dial address is outside 100.64.0.0/10')
    if type(port) is not int or not 1 <= port <= 65535:
        raise OSError('Tailnet dial port must be an integer from 1 through 65535')

    # tailscaled checks for the lowercase string "upgrade" in Connection.
    request = (
        'POST /localapi/v0/dial HTTP/1.1\r\n'
        'Host: local-tailscaled.sock\r\n'
        'Connection: upgrade\r\n'
        'Upgrade: ts-dial\r\n'
        f'Dial-Host: {host}\r\n'
        f'Dial-Port: {port}\r\n'
        'Dial-Network: tcp\r\n'
        'Content-Length: 0\r\n\r\n'
    ).encode('ascii')
    async with asyncio.timeout(timeout):
        reader, writer = await asyncio.open_unix_connection(path, limit=_HEADER_LIMIT)
        try:
            if before_dispatch is not None:
                before_dispatch()
            writer.write(request)
            await writer.drain()
            try:
                head = await reader.readuntil(_HEAD_END)
            except asyncio.LimitOverrunError:
                raise OSError('Tailnet dial response headers are too large') from None
            if len(head) > _HEADER_LIMIT:
                raise OSError('Tailnet dial response headers are too large')
            await _check_upgrade(head, reader, f'{host}:{port}'.encode('ascii'))
        except BaseException:
            # Abort synchronously so cancellation cannot interrupt cleanup.
            writer.transport.abort()
            raise
    return reader, writer


async def ping_tailnet(
    address: str, *, before_dispatch: Callable[[], None], path: Path = _SOCKET, timeout: float = 1.5,
) -> float | None:
    """Measure a TSMP round trip without opening a second connection to the phone's picture port."""
    try:
        host = IPv4Address(address)
        if host not in _TAILNET:
            return None
        request = (
            f'POST /localapi/v0/ping?ip={host}&type=TSMP HTTP/1.1\r\n'
            'Host: local-tailscaled.sock\r\nConnection: close\r\nContent-Length: 0\r\n\r\n'
        ).encode('ascii')
        async with asyncio.timeout(timeout):
            reader, writer = await asyncio.open_unix_connection(path, limit=_HEADER_LIMIT)
            try:
                before_dispatch()
                writer.write(request)
                await writer.drain()
                head = await reader.readuntil(_HEAD_END)
                status, *fields = head[:-len(_HEAD_END)].split(b'\r\n')
                lengths = [match for field in fields if (match := _ERROR_LENGTH.fullmatch(field))]
                if (not status.startswith(b'HTTP/1.1 200 ') or len(head) > _HEADER_LIMIT
                        or len(lengths) != 1 or any(field.lower().startswith(b'transfer-encoding:') for field in fields)):
                    return None
                result = json.loads(await reader.readexactly(int(lengths[0][1])))
            finally:
                writer.transport.abort()
    except (OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError):
        return None
    if (not isinstance(result, dict) or result.get('Err') or result.get('IP') != str(host)
            or result.get('NodeIP') not in ('', None, str(host)) or result.get('IsLocalIP')):
        return None
    seconds = result.get('LatencySeconds')
    if type(seconds) in (int, float) and 0 <= seconds <= timeout:
        return round(seconds * 1_000, 2)
    return None
