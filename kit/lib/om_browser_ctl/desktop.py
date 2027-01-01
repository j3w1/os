"""The browser's private display (:47), for what the page tools cannot reach: browser UI, native
dialogs, extension popups. xwd takes the screenshot (converted to PNG here, standard library only),
xdotool sends input, xclip reads and sets the clipboard. All three come with the OM Browser
packages; they reach the X server through the folder socket bound into the controller's unit and
the cookie in /run/om-browser/xauth.

Typed text is passed on stdin, never in a command line, but it is not for secrets: the page sees
ordinary key events and the owner's viewer shows them. The clipboard is the display's own: the
owner's viewer can synchronise it with the device the owner uses, so reading it needs control.

The desktop's size (#526): while the owner holds control on OM Browser, the viewer may resize the display to its
own size (om_browser_ui.rfb). restore_size() gives the agents AGENTS_SIZE back when they get control again. It speaks
RFB to the instance's vnc.sock as one more shared viewer, because xrandr is not among the OM Browser packages: it reads
the screen layout Xvnc reports, asks for AGENTS_SIZE with the same screen id, and waits for Xvnc's answer.
"""
from __future__ import annotations

import asyncio
import errno
import os
import pathlib
import re
import socket
import stat
import struct
import sys
import zlib

from .control import Refused

KEYS = re.compile(r'[A-Za-z0-9_]+(?:\+[A-Za-z0-9_]+)*(?: [A-Za-z0-9_]+(?:\+[A-Za-z0-9_]+)*){0,7}\Z')
BUTTONS = {'left': '1', 'middle': '2', 'right': '3'}
SCROLL = {'up': '4', 'down': '5', 'left': '6', 'right': '7'}
MAX_CLIPBOARD = 64 * 1024
MAX_WINDOWS = 50
#: At 8 ms/key, each child types at most about half a second before the controller checks admission again.
TYPE_CHUNK = 64
#: Where the unit's bind puts the X server's socket folder (BindPaths=RUNTIME/X11:/tmp/.X11-unix).
X11_DIR = pathlib.Path('/tmp/.X11-unix')
#: The desktop size the agents work at on OM Browser (its Xvnc -geometry); the owner's resize ends there.
AGENTS_SIZE = (1600, 1000)
#: The longest a restore may take, connect to Xvnc's answer; agents' input waits for it (Control.before_input).
RESTORE_TIMEOUT = 5.0
#: RFB: the ExtendedDesktopSize pseudo-encoding, and its reason for an answer to this client's own request.
EXTENDED_DESKTOP_SIZE = -308
REASON_THIS_CLIENT = 1
#: ExtendedDesktopSize status codes (RFB community extension), for the log.
RESIZE_STATUS = {0: 'ok', 1: 'prohibited', 2: 'out_of_resources', 3: 'invalid_layout'}


class Desktop:
    def __init__(self, config, runner=None, *, display: str | None = None, authority=None, spawn=None, log=None):
        self.config = config
        #: The X display and the cookie this object drives: the browser's own unless another one is given.
        self.display = display or getattr(config, 'display', None)
        self.authority = pathlib.Path(authority) if authority is not None else getattr(config, 'xauthority', None)
        self.runner = runner or self._run
        #: How a long-running child (serve_selection) starts; fixtures give a fake process.
        self.spawn = spawn or asyncio.create_subprocess_exec
        self.running: set = set()
        self.x11_dir = X11_DIR
        self.log = log or (lambda text: print(text, file=sys.stderr, flush=True))
        #: The last restore_size result, kept for diagnosis (sizes, never anything the desktop shows).
        self.size_state: dict | None = None

    def kill_all(self):
        """The owner took over or stopped agents: input still being typed or clicked ends now."""
        for proc in list(self.running):
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass

    def env(self) -> dict:
        return {'DISPLAY': self.display, 'XAUTHORITY': str(self.authority), 'PATH': '/usr/bin',
                'HOME': str(self.config.home), 'LANG': 'C.UTF-8'}

    async def _run(self, argv: list, *, stdin: bytes | None = None, timeout: float = 10.0, detach=False) -> tuple:
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL if detach else asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL if detach else asyncio.subprocess.PIPE, env=self.env(), cwd='/')
        except FileNotFoundError:
            raise Refused('desktop_unavailable', argv[0] + ' is not installed (the OM Browser packages: sudo omctl '
                          'host update apply --missing).') from None
        self.running.add(proc)
        try:
            out, err = await asyncio.wait_for(proc.communicate(stdin), timeout)
        except TimeoutError:
            raise Refused('desktop_timeout', argv[0] + ' did not finish in time.') from None
        finally:
            # A timeout, a cancelled call or a takeover: the child never outlives its call.
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
            # Cancellation or a failed exit readback must not forget a possibly-live input child.
            if proc.returncode is not None:
                self.running.discard(proc)
        if proc.returncode < 0:
            raise Refused('desktop_interrupted', argv[0] + ' was stopped (the owner took over or stopped agents).')
        return proc.returncode, out or b'', err or b''

    async def _ok(self, argv, **kw) -> bytes:
        rc, out, err = await self.runner(argv, **kw)
        if rc != 0:
            raise Refused('desktop_failed', argv[0].rsplit('/', 1)[-1] + ' failed: '
                          + err.decode('utf-8', 'replace').strip()[:200])
        return out

    async def screenshot(self, *, offload=False, region=None) -> tuple:
        """(PNG bytes, width, height) for the display or its requested region."""
        data = await self._read_root()
        if offload:
            return await asyncio.to_thread(self._encode_screenshot, data, region)
        return self._encode_screenshot(data, region)

    @staticmethod
    def _encode_screenshot(data, region=None):
        width, height, rows = Desktop._screen_rgb(data, region)
        return png(width, height, rows), width, height

    @staticmethod
    def _screen_rgb(data, region):
        return xwd_rgb(data, region=region)

    async def _read_root(self):
        return await self._ok(['/usr/bin/xwd', '-root', '-silent'], timeout=20)

    async def capture(self, *, region=None, offload=False) -> tuple:
        """([row RGB bytes], width, height) from the local display, in memory only."""
        data = await self._read_root()
        if offload:
            width, height, rgb_rows = await asyncio.to_thread(self._screen_rgb, data, region)
        else:
            width, height, rgb_rows = self._screen_rgb(data, region)
        return rgb_rows, width, height

    async def geometry(self) -> tuple:
        """(width, height) of the display, as the X server reports it."""
        out = await self._ok(['/usr/bin/xdotool', 'getdisplaygeometry'])
        parts = out.decode('ascii', 'replace').split()
        if len(parts) != 2 or not all(p.isdigit() for p in parts):
            raise Refused('desktop_failed', 'xdotool reported no display size.')
        return int(parts[0]), int(parts[1])

    async def focused(self) -> str:
        """The top-level window that has the keyboard focus, as a window number."""
        out = await self._ok(['/usr/bin/xdotool', 'getwindowfocus'])
        wid = out.decode('ascii', 'replace').strip()
        if not wid.isdigit():
            raise Refused('desktop_failed', 'xdotool reported no focused window.')
        return wid

    async def window_geometry(self, wid: str) -> dict:
        """{x, y, width, height} of one window, absolute on the display."""
        out = await self._ok(['/usr/bin/xdotool', 'getwindowgeometry', '--shell', wid])
        g = dict(line.split('=', 1) for line in out.decode('utf-8', 'replace').splitlines() if '=' in line)
        if not all(g.get(k, '').lstrip('-').isdigit() for k in ('X', 'Y', 'WIDTH', 'HEIGHT')):
            raise Refused('desktop_failed', 'xdotool reported no geometry for a window.')
        return {k.lower(): int(g[k]) for k in ('X', 'Y', 'WIDTH', 'HEIGHT')}

    async def search(self, *args: str) -> list:
        """Window numbers xdotool's search finds (none is an empty list, not a failure)."""
        rc, out, err = await self.runner(['/usr/bin/xdotool', 'search', *args])
        found = out.decode('ascii', 'replace').split()
        if rc == 1 and not found and not err.strip():
            return []
        if rc != 0 or not all(w.isdigit() for w in found):
            raise Refused('desktop_failed', 'xdotool search failed.')
        return found

    async def windows(self, *, top_level: bool = False) -> list:
        out = await self._ok(['/usr/bin/xdotool', 'search', '--onlyvisible', *(('--maxdepth', '1') if top_level else ()),
                              '--name', ''])
        result = []
        for wid in out.decode().split()[:MAX_WINDOWS]:
            if not wid.isdigit():
                continue
            rc, name, _ = await self.runner(['/usr/bin/xdotool', 'getwindowname', wid])
            rc2, geo, _ = await self.runner(['/usr/bin/xdotool', 'getwindowgeometry', '--shell', wid])
            g = dict(line.split('=', 1) for line in geo.decode('utf-8', 'replace').splitlines() if '=' in line) if rc2 == 0 else {}
            result.append({'window': wid, 'name': name.decode('utf-8', 'replace').strip()[:200] if rc == 0 else None,
                           **{k.lower(): int(g[k]) for k in ('X', 'Y', 'WIDTH', 'HEIGHT') if g.get(k, '').lstrip('-').isdigit()}})
        return result

    async def focus(self, window: str):
        if not isinstance(window, str) or not window.isdigit():
            raise Refused('invalid', 'window is a window number from the windows action.')
        await self._ok(['/usr/bin/xdotool', 'windowactivate', '--sync', window])

    async def key(self, keys: str, *, check=None, guard=None):
        if not isinstance(keys, str) or not KEYS.fullmatch(keys):
            raise Refused('invalid', 'keys is a combination such as ctrl+l, Return or ctrl+shift+t (up to 8, spaced).')
        if guard is None:
            await self._ok(['/usr/bin/xdotool', 'key', '--clearmodifiers', *keys.split()])
            return
        for combo in keys.split():
            if check is not None:
                check()
            await guard()
            await self._ok(['/usr/bin/xdotool', 'key', '--clearmodifiers', combo])

    async def type(self, text: str, *, check=None, guard=None):
        if not isinstance(text, str) or not text or len(text) > 4000 or '\x00' in text:
            raise Refused('invalid', 'text is 1 to 4000 characters.')
        chunk = 1 if guard is not None else TYPE_CHUNK
        for start in range(0, len(text), chunk):
            if check is not None:
                check()
            if guard is not None:
                await guard()
            await self._ok(['/usr/bin/xdotool', 'type', '--clearmodifiers', '--delay', '8', '--file', '-'],
                           stdin=text[start:start + chunk].encode(), timeout=5)
        if check is not None:
            check()

    async def click(self, x: int, y: int, button: str = 'left', clicks: int = 1):
        _point(x, y)
        if button not in BUTTONS or clicks not in (1, 2, 3):
            raise Refused('invalid', 'button is left, middle or right; clicks 1 to 3.')
        await self._ok(['/usr/bin/xdotool', 'mousemove', '--sync', str(x), str(y), 'click', '--repeat', str(clicks),
                        BUTTONS[button]])

    async def move(self, x: int, y: int):
        _point(x, y)
        await self._ok(['/usr/bin/xdotool', 'mousemove', '--sync', str(x), str(y)])

    async def swipe(self, x: int, y: int, end_x: int, end_y: int):
        _point(x, y)
        _point(end_x, end_y)
        argv = ['/usr/bin/xdotool', 'mousemove', '--sync', str(x), str(y), 'mousedown', '1']
        # Let VNC send intermediate positions before the button is released.
        for step in range(1, 7):
            argv += ['sleep', '0.04', 'mousemove', str(x + (end_x - x) * step // 6),
                     str(y + (end_y - y) * step // 6)]
        await self._ok([*argv, 'sleep', '0.04', 'mouseup', '1'])

    async def scroll(self, x: int, y: int, direction: str, amount: int = 3):
        _point(x, y)
        if direction not in SCROLL or not isinstance(amount, int) or not 1 <= amount <= 30:
            raise Refused('invalid', 'direction is up, down, left or right; amount 1 to 30.')
        await self._ok(['/usr/bin/xdotool', 'mousemove', '--sync', str(x), str(y), 'click', '--repeat', str(amount),
                        SCROLL[direction]])

    async def clipboard_get(self) -> str:
        rc, out, err = await self.runner(['/usr/bin/xclip', '-selection', 'clipboard', '-o'], timeout=5)
        if rc != 0:
            return ''              # an empty clipboard: xclip says "target STRING not available"
        return out[:MAX_CLIPBOARD].decode('utf-8', 'replace')

    async def clipboard_clear(self, *, timeout: float = 10.0) -> dict:
        """Empty the display's clipboard and its primary selection (the viewer's paste sets both): what the owner pasted
        while in control does not outlive that control. Each on its own, so one that fails does not keep the other
        full; each xclip call is bounded by `timeout`. {selection: why} of those that could not be emptied (empty when
        both were)."""
        failed = {}
        for selection in ('clipboard', 'primary'):
            try:
                await self._ok(['/usr/bin/xclip', '-selection', selection, '-i'], stdin=b'', detach=True,
                               timeout=timeout)
            except Refused as r:
                failed[selection] = r.code
            except Exception as e:
                failed[selection] = type(e).__name__
        return failed

    async def display_reachable(self, timeout: float = 1.0) -> tuple:
        """(True, None) when a new X client could reach this display now, else (False, reason). The X socket folder
        is bound into the unit's private /tmp; when that bind is lost (#335) no new client (xclip, xdotool) connects,
        while the ones already connected keep working. Checks the folder and the socket, then opens a connection
        and closes it at once: no X protocol byte is sent, so the server only sees a client that left. The connect
        is bounded by `timeout`."""
        number = str(self.display or '').lstrip(':').split('.', 1)[0]
        if not number.isdigit():
            return False, 'no_display'
        try:
            if not stat.S_ISDIR(os.stat(self.x11_dir).st_mode):
                return False, 'x11_folder_missing'
        except FileNotFoundError:
            return False, 'x11_folder_missing'
        except OSError as e:
            return False, 'x11_folder_' + errno.errorcode.get(e.errno, 'error')
        path = self.x11_dir / ('X' + number)
        try:
            if not stat.S_ISSOCK(os.stat(path).st_mode):
                return False, 'x_socket_missing'
        except FileNotFoundError:
            return False, 'x_socket_missing'
        except OSError as e:
            return False, 'x_socket_' + errno.errorcode.get(e.errno, 'error')
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.setblocking(False)
        try:
            await asyncio.wait_for(asyncio.get_running_loop().sock_connect(sock, str(path)), timeout)
        except TimeoutError:
            return False, 'connect_timeout'
        except OSError as e:
            return False, 'connect_failed:' + errno.errorcode.get(e.errno, 'error')
        finally:
            sock.close()
        return True, None

    @property
    def vnc_socket(self) -> pathlib.Path:
        """The instance's RFB socket (Xvnc -rfbunixpath), in the runtime folder the controller's unit can write."""
        instance = getattr(self.config, 'instance', None)
        return pathlib.Path(instance.runtime) / 'vnc.sock'

    async def restore_size(self, size: tuple = AGENTS_SIZE, *, timeout: float = RESTORE_TIMEOUT, still=None) -> dict:
        """Give the agents the desktop at `size` again (#526), after the owner's control on OM Browser. Never
        raises, at most `timeout` seconds. Nothing on a display that
        is not the browser's own, and nothing when no new X client reaches the display (the unit's bind is lost, or a
        test's machine has none: the X socket folder is checked first, so nothing under /run is touched then). A
        failure is logged with the sizes and kept in size_state; the agents then work at whatever size the desktop has.
        `still`, when given, is asked right before the resize is sent: if the agents no longer hold control (the owner
        took it back while Xvnc was slow), nothing is sent, so the owner's own size stands (review a12 A6).
        Returns {'result': 'restored' | 'unchanged' | 'skipped' | 'failed', ...}."""
        instance = getattr(self.config, 'instance', None)
        if instance is None or self.display != getattr(self.config, 'display', None):
            self.size_state = {'result': 'skipped', 'reason': 'not_resizable'}
            return self.size_state
        try:
            reachable, why = await self.display_reachable()
        except Exception as e:                      # a probe that fails is a display that is not reachable
            reachable, why = False, type(e).__name__
        if not reachable:
            self.size_state = {'result': 'skipped', 'reason': 'display_unreachable:' + str(why)}
            return self.size_state
        state = {'asked': list(size)}
        try:
            await asyncio.wait_for(self._restore(size, state, still), timeout)
        except Exception as e:                      # never raises: agents get control whatever happened here
            reason = type(e).__name__ + (': ' + str(e) if str(e) else '')
            state.update(result='failed', reason=state.get('reason') or reason)
        if state.get('result') == 'failed':
            self.log('<4>om-browser-controller: the desktop size was not restored for the agents (' + state['reason']
                     + '; before ' + 'x'.join(map(str, state.get('before') or ['?'])) + ', asked '
                     + 'x'.join(map(str, size)) + ').')
        self.size_state = state
        return state

    async def _restore(self, size: tuple, state: dict, still=None):
        reader, writer = await asyncio.open_unix_connection(str(self.vnc_socket), limit=1 << 16)
        try:
            version = await reader.readexactly(12)
            if not version.startswith(b'RFB 003.'):
                raise ValueError('not an RFB server')
            writer.write(b'RFB 003.008\n')
            count = (await reader.readexactly(1))[0]
            if count == 0:
                raise ValueError('the server refused the connection')
            if 1 not in await reader.readexactly(count):
                raise ValueError('no security type None')
            writer.write(b'\x01')
            if struct.unpack('>I', await reader.readexactly(4))[0] != 0:
                raise ValueError('the security handshake failed')
            writer.write(b'\x01')                     # shared: the owner's and other viewers stay connected
            init = await reader.readexactly(24)
            state['before'] = list(struct.unpack('>HH', init[:4]))
            bytes_per_pixel = max(1, init[4] // 8)
            await reader.readexactly(struct.unpack('>I', init[20:24])[0])
            # Raw and ExtendedDesktopSize only, then one update: its ExtendedDesktopSize rectangle is the layout.
            writer.write(struct.pack('>BxHii', 2, 2, 0, EXTENDED_DESKTOP_SIZE)
                         + struct.pack('>BBHHHH', 3, 0, 0, 0, 1, 1))
            await writer.drain()
            _reason, _status, width, height, screens = await read_layout(reader, bytes_per_pixel)
            state['before'] = [width, height]
            if (width, height) == tuple(size):
                state['result'] = 'unchanged'
                return
            if not screens:
                raise ValueError('Xvnc reported no screen')
            screen_id, flags = screens[0][0], screens[0][5]
            if still is not None and not still():
                state.update(result='skipped', reason='owner_has_control')
                return
            writer.write(struct.pack('>BxHHBx', 251, size[0], size[1], 1)
                         + struct.pack('>IHHHHI', screen_id, 0, 0, size[0], size[1], flags)
                         + struct.pack('>BBHHHH', 3, 1, 0, 0, 1, 1))
            await writer.drain()
            while True:
                reason, status, width, height, _ = await read_layout(reader, bytes_per_pixel)
                if reason == REASON_THIS_CLIENT:
                    break
            state['after'] = [width, height]
            if status != 0:
                state.update(result='failed', reason='Xvnc answered ' + RESIZE_STATUS.get(status, str(status)))
                return
            state['result'] = 'restored'
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass

    async def serve_selection(self, data: bytes, target: str | None = None):
        """Own the display's CLIPBOARD with `data` (as `target`; xclip's own text targets when None), xclip in the
        foreground (-quiet), and return its process: it serves pastes until release() ends it, and the selection is
        empty again once it has exited. It is one of the running children kill_all() ends."""
        try:
            proc = await self.spawn(
                '/usr/bin/xclip', '-quiet', '-selection', 'clipboard', *(('-t', target) if target else ()), '-i',
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                env=self.env(), cwd='/')
        except FileNotFoundError:
            raise Refused('desktop_unavailable', 'xclip is not installed.') from None
        self.running.add(proc)
        try:
            proc.stdin.write(data)
            await proc.stdin.drain()
            proc.stdin.close()
        except (ConnectionError, OSError):
            await self.release(proc)
            raise Refused('desktop_failed', 'xclip did not take the clipboard.') from None
        return proc

    async def release(self, proc):
        """End a serve_selection process and wait until it has exited."""
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        await proc.wait()
        if proc.returncode is not None:
            self.running.discard(proc)

    async def selection(self, target: str | None = None, limit: int = MAX_CLIPBOARD) -> bytes | None:
        """What the CLIPBOARD holds (as `target`, or as text), or None when nobody serves it."""
        rc, out, _ = await self.runner(['/usr/bin/xclip', '-selection', 'clipboard', *(('-t', target) if target else ()),
                                        '-o'], timeout=5)
        return out[:limit] if rc == 0 else None

    async def clipboard_set(self, text: str):
        if not isinstance(text, str) or len(text) > 4000 or '\x00' in text:
            raise Refused('invalid', 'text is at most 4000 characters.')
        # xclip stays behind to serve the selection; its output is not waited for.
        await self._ok(['/usr/bin/xclip', '-selection', 'clipboard', '-i'], stdin=text.encode(), detach=True)


async def read_layout(reader, bytes_per_pixel: int) -> tuple:
    """Read server messages until a framebuffer update carries an ExtendedDesktopSize rectangle: (reason, status,
    width, height, [(id, x, y, width, height, flags), ...]). Raw pixels, bells and clipboard text are read and
    dropped; any other message or encoding is an error (only Raw and ExtendedDesktopSize were asked for)."""
    while True:
        kind = (await reader.readexactly(1))[0]
        if kind == 2:                               # Bell
            continue
        if kind == 3:                               # ServerCutText, plain (the extended clipboard was not asked for)
            length = struct.unpack('>xxxi', await reader.readexactly(7))[0]
            if not 0 <= length <= 1 << 24:
                raise ValueError('a clipboard message of an unexpected length')
            await reader.readexactly(length)
            continue
        if kind == 1:                               # SetColourMapEntries
            await reader.readexactly(6 * struct.unpack('>xxxH', await reader.readexactly(5))[0])
            continue
        if kind != 0:
            raise ValueError('an unexpected server message ' + str(kind))
        rects = struct.unpack('>xH', await reader.readexactly(3))[0]
        layout = None
        for _ in range(rects):
            x, y, width, height, encoding = struct.unpack('>HHHHi', await reader.readexactly(12))
            if encoding == 0:
                left = width * height * bytes_per_pixel
                while left:
                    left -= len(await reader.readexactly(min(left, 1 << 16)))
            elif encoding == EXTENDED_DESKTOP_SIZE:
                count = (await reader.readexactly(4))[0]
                screens = [struct.unpack('>IHHHHI', await reader.readexactly(16)) for _ in range(count)]
                layout = (x, y, width, height, screens)
            else:
                raise ValueError('an unexpected encoding ' + str(encoding))
        if layout is not None:
            return layout


def crop(rows: list, x: int, y: int, width: int, height: int) -> list:
    """The RGB rows of one rectangle inside an image (the caller checked it lies inside)."""
    return [row[x * 3:(x + width) * 3] for row in rows[y:y + height]]


def _point(x, y):
    if not all(isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 20000 for v in (x, y)):
        raise Refused('invalid', 'x and y are desktop pixel coordinates from a browser_desktop screenshot.')


# ---------- XWD to PNG ----------

def xwd_rgb(data: bytes, *, region=None) -> tuple:
    """(width, height, [row RGB bytes]) of an xwd dump of a TrueColor display (24 or 32 bits per pixel)."""
    if len(data) < 100:
        raise Refused('desktop_failed', 'xwd wrote no image.')
    h = struct.unpack('>25I', data[:100])
    header_size, version, fmt, depth, width, height = h[0], h[1], h[2], h[3], h[4], h[5]
    byte_order, bpp, bpl, visual = h[7], h[11], h[12], h[13]
    red, green, blue, ncolors = h[14], h[15], h[16], h[19]
    if version != 7 or fmt != 2 or bpp not in (24, 32) or visual not in (4, 5) or not width or not height:
        raise Refused('desktop_failed', 'Unsupported display format (depth ' + str(depth) + ', ' + str(bpp) + ' bits).')
    offset = header_size + ncolors * 12
    if len(data) < offset + bpl * height:
        raise Refused('desktop_failed', 'xwd wrote a truncated image.')
    x, y, w, h = (0, 0, width, height) if region is None else region
    if not (0 <= x < x + w <= width and 0 <= y < y + h <= height):
        raise Refused('phone_display', 'The phone picture no longer matches its viewport.')
    step = bpp // 8
    # Where each channel's byte sits inside a pixel, from its mask and the image byte order.
    def index(mask):
        shift = {0xff: 0, 0xff00: 1, 0xff0000: 2, 0xff000000: 3}.get(mask)
        if shift is None or shift >= step:
            raise Refused('desktop_failed', 'Unsupported colour masks.')
        return shift if byte_order == 0 else step - 1 - shift
    r, g, b = index(red), index(green), index(blue)
    rows = []
    for index_y in range(y, y + h):
        start = offset + index_y * bpl + x * step
        row = data[start:start + w * step]
        rgb = bytearray(w * 3)
        rgb[0::3] = row[r::step]
        rgb[1::3] = row[g::step]
        rgb[2::3] = row[b::step]
        rows.append(bytes(rgb))
    return w, h, rows


def png(width: int, height: int, rows: list) -> bytes:
    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack('>I', len(body)) + kind + body + struct.pack('>I', zlib.crc32(kind + body) & 0xffffffff)
    raw = b''.join(b'\x00' + row for row in rows)
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(raw, 6)) + chunk(b'IEND', b''))
