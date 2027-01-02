#!/usr/bin/env python3
"""Hosted Arch Linux container proof for OM Browser GTK 3 Save As / Open File dialogs (#420).

Runs inside an Arch Linux container (with current gdk-pixbuf2, glycin, bubblewrap, gtk3,
shared-mime-info, adwaita-icon-theme, and Xvfb) in GitHub Actions PR CI.
Proves:
1. glycin does not claim image/x-icns and gdk-pixbuf2 still decodes our shipped ICNS icon.
2. MIME types for uploaded .pdf, .png and .docx files are identical with and without
   om_browser_launch.chromium_env()'s prepended XDG_DATA_DIRS.
3. Negative control: under openat2 -> ENOSYS (systemd RestrictSUIDSGID=yes), GTK 3's
   GtkFileChooserDialog aborts in ensure_surface_for_gicon without our GTK env.
4. Positive proof: under the same openat2 -> ENOSYS filter WITH om_browser_launch.chromium_env()'s
   XDG_CONFIG_DIRS, XDG_DATA_DIRS and G_RESOURCE_OVERLAYS, both Save As and Open File dialogs
   open cleanly, navigate mixed files (PNG/SVG/PDF/DOCX), and confirm a save path.
"""
from __future__ import annotations

import http.server
import json
import os
import pathlib
import select
import shutil
import subprocess
import sys
import tempfile
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
PATHS = frozenset({
    'kit/lib/om_browser_launch.py',
    'kit/lib/om_browser.py',
    'kit/browser/engine/lib/engine.js',
    'kit/browser/engine/lib/policy.js',
    'kit/templates/chromium-policy-om-browser.json',
    'kit/templates/om-browser.service',
    'tools/try-browser-file-dialog.py',
    '.github/workflows/pr.yml',
})

MIME_PROBE = r'''
import json, sys
import gi
gi.require_version('Gio', '2.0')
from gi.repository import Gio
out = {}
for path in sys.argv[1:]:
    info = Gio.File.new_for_path(path).query_info('standard::content-type', Gio.FileQueryInfoFlags.NONE, None)
    out[path.rsplit('.', 1)[-1]] = info.get_content_type()
print(json.dumps(out, sort_keys=True))
'''

DIALOG_PROBE = r'''
import ctypes, errno, os, struct, sys

# Match systemd RestrictSUIDSGID=yes: openat2(2) -> ENOSYS (437 on x86_64 and aarch64).
arch = 0xc000003e if os.uname().machine == 'x86_64' else 0xc00000b7
insns = [
    (0x20, 0, 0, 4), (0x15, 1, 0, arch), (0x06, 0, 0, 0x80000000),
    (0x20, 0, 0, 0), (0x15, 0, 1, 437), (0x06, 0, 0, 0x00050000 | errno.ENOSYS),
    (0x06, 0, 0, 0x7fff0000),
]
class SockFprog(ctypes.Structure):
    _fields_ = [('len', ctypes.c_ushort), ('filter', ctypes.c_void_p)]
raw = b''.join(struct.pack('=HBBI', *i) for i in insns)
buf = ctypes.create_string_buffer(raw, len(raw))
prog = SockFprog(len(insns), ctypes.addressof(buf))
libc = ctypes.CDLL(None, use_errno=True)
libc.prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
libc.prctl.restype = ctypes.c_int
assert libc.prctl(38, 1, 0, 0, 0) == 0, 'PR_SET_NO_NEW_PRIVS failed'
assert libc.prctl(22, 2, ctypes.addressof(prog), 0, 0) == 0, 'PR_SET_SECCOMP failed'

testdir = sys.argv[1]
import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gtk, GLib, GdkPixbuf

def pump(ms=400):
    GLib.timeout_add(ms, lambda: (Gtk.main_quit(), False)[1])
    Gtk.main()

dlg = Gtk.FileChooserDialog(title='Open file', action=Gtk.FileChooserAction.OPEN)
dlg.add_buttons('_Cancel', Gtk.ResponseType.CANCEL, '_Open', Gtk.ResponseType.OK)
preview = Gtk.Image()
dlg.set_preview_widget(preview)
def on_update_preview(chooser):
    fn = chooser.get_preview_filename()
    if fn and os.path.isfile(fn):
        try:
            pb = GdkPixbuf.Pixbuf.new_from_file_at_size(fn, 128, 128)
            preview.set_from_pixbuf(pb)
            chooser.set_preview_widget_active(True)
        except Exception:
            chooser.set_preview_widget_active(False)
dlg.connect('update-preview', on_update_preview)
dlg.set_current_folder(testdir)
dlg.show_all()
pump(400)
for name in ('sample.png', 'sample.svg', 'sample.pdf', 'sample.docx'):
    dlg.select_filename(os.path.join(testdir, name))
    pump(150)
dlg.destroy()

dlg2 = Gtk.FileChooserDialog(title='Save as', action=Gtk.FileChooserAction.SAVE)
dlg2.add_buttons('_Cancel', Gtk.ResponseType.CANCEL, '_Save', Gtk.ResponseType.OK)
dlg2.set_current_folder(testdir)
dlg2.set_current_name('saved-report.pdf')
dlg2.show_all()
GLib.timeout_add(400, lambda: (dlg2.response(Gtk.ResponseType.OK), False)[1])
resp = dlg2.run()
saved = dlg2.get_filename()
dlg2.destroy()
assert resp == Gtk.ResponseType.OK and saved and saved.endswith('saved-report.pdf'), (resp, saved)
print('GTK3_A2_OK', saved)
'''


def needed(paths) -> bool:
    """Run the Arch container trial when browser launcher/doctor/unit/CI files change."""
    return not paths or bool(PATHS & set(paths))


def _find_save_dialog(env) -> list[str]:
    res = subprocess.run(
        ['xdotool', 'search', '--onlyvisible', '--name', 'Save'],
        env=env, capture_output=True, text=True,
    )
    if res.returncode != 0:
        return []
    return [line.strip() for line in res.stdout.splitlines() if line.strip()]


def _start_xvfb(timeout: float = 10.0) -> tuple[subprocess.Popen, str]:
    r_fd, w_fd = os.pipe()
    proc = None
    try:
        proc = subprocess.Popen(
            ['Xvfb', '-displayfd', str(w_fd), '-screen', '0', '1280x800x24'],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            pass_fds=(w_fd,),
        )
        os.close(w_fd)
        w_fd = -1
        buf = bytearray()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            rem = max(0.0, deadline - time.monotonic())
            ready, _, _ = select.select([r_fd], [], [], min(rem, 0.25))
            if ready:
                chunk = os.read(r_fd, 64)
                if not chunk:
                    break
                buf.extend(chunk)
                if b'\n' in buf:
                    display_num = buf.split(b'\n', 1)[0].decode('ascii').strip()
                    if display_num.isdigit():
                        return proc, f':{display_num}'
                    raise RuntimeError(f'Unexpected Xvfb -displayfd output: {display_num!r}')
            if proc.poll() is not None:
                raise RuntimeError(f'Xvfb exited early (rc={proc.returncode})')
        raise RuntimeError(f'Timed out waiting for Xvfb -displayfd after {timeout:.1f}s')
    except Exception:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        raise
    finally:
        for fd in (r_fd, w_fd):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass


class _PipeCDP:
    """Minimal synchronous CDP client over Chromium's --remote-debugging-pipe (fds 3 & 4)."""

    STARTUP_TIMEOUT = 45.0
    DEFAULT_TIMEOUT = 15.0
    STDERR_TAIL_BYTES = 4096

    def __init__(self, argv, env):
        cmd_r, cmd_w = os.pipe()
        out_r, out_w = os.pipe()

        def _preexec():
            cr, ow = cmd_r, out_w
            if ow == 3:
                ow = os.dup(ow)
            if cr != 3:
                os.dup2(cr, 3)
            if ow != 4:
                os.dup2(ow, 4)
            os.set_inheritable(3, True)
            os.set_inheritable(4, True)
            os.closerange(5, max(1024, os.sysconf('SC_OPEN_MAX')))

        try:
            self.proc = subprocess.Popen(
                argv, env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                bufsize=0, close_fds=False, preexec_fn=_preexec,
            )
        except Exception:
            for fd in (cmd_r, cmd_w, out_r, out_w):
                try:
                    os.close(fd)
                except OSError:
                    pass
            raise
        os.close(cmd_r)
        os.close(out_w)
        self._wfd: int | None = cmd_w
        self._rfd: int | None = out_r
        stop_r, stop_w = os.pipe()
        self._stop_r: int | None = stop_r
        self._stop_w: int | None = stop_w
        self._stop_event = threading.Event()
        self._next_id = 0
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._pending: dict[int, dict] = {}
        self.events: list[dict] = []
        self._closed = False
        self._ready = False
        self._stderr_lock = threading.Lock()
        self._stderr_tail = bytearray()
        self._stderr_reader = threading.Thread(target=self._drain_stderr, daemon=True)
        self._stderr_reader.start()
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _drain_stderr(self):
        stream = self.proc.stderr
        if stream is None or self._stop_r is None:
            return
        fd = stream.fileno()
        stop_r = self._stop_r
        try:
            while not self._stop_event.is_set():
                ready, _, _ = select.select([fd, stop_r], [], [])
                if self._stop_event.is_set() or stop_r in ready:
                    break
                if fd in ready:
                    chunk = os.read(fd, self.STDERR_TAIL_BYTES)
                    if not chunk:
                        break
                    with self._stderr_lock:
                        self._stderr_tail.extend(chunk)
                        if len(self._stderr_tail) > self.STDERR_TAIL_BYTES:
                            del self._stderr_tail[:-self.STDERR_TAIL_BYTES]
        except OSError:
            pass

    def _read_loop(self):
        buf = bytearray()
        rfd = self._rfd
        stop_r = self._stop_r
        try:
            if rfd is None or stop_r is None:
                return
            while not self._stop_event.is_set():
                ready, _, _ = select.select([rfd, stop_r], [], [])
                if self._stop_event.is_set() or stop_r in ready:
                    break
                if rfd in ready:
                    chunk = os.read(rfd, 65536)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    while True:
                        nul = buf.find(0)
                        if nul < 0:
                            break
                        raw = bytes(buf[:nul])
                        del buf[:nul + 1]
                        if not raw:
                            continue
                        msg = json.loads(raw.decode('utf-8'))
                        with self._cond:
                            if 'id' in msg:
                                self._pending[msg['id']] = msg
                            else:
                                self.events.append(msg)
                            self._cond.notify_all()
        except OSError:
            pass
        finally:
            with self._cond:
                self._closed = True
                self._cond.notify_all()

    def _exit_code(self, wait: float = 0.0):
        rc = self.proc.poll()
        if rc is None and wait > 0:
            try:
                rc = self.proc.wait(timeout=wait)
            except subprocess.TimeoutExpired:
                rc = self.proc.poll()
        return rc

    def _stderr_snippet(self, *, wait_eof: float = 0.0) -> str:
        if wait_eof > 0 and self._stderr_reader.is_alive():
            self._stderr_reader.join(timeout=wait_eof)
        with self._stderr_lock:
            data = bytes(self._stderr_tail)
        return data.decode('utf-8', errors='replace').strip()

    def wait_ready(self, timeout: float = STARTUP_TIMEOUT) -> dict:
        """Wait for Chromium's debugging pipe to answer Browser.getVersion within one bounded startup limit."""
        result = self.send('Browser.getVersion', timeout=timeout)
        self._ready = True
        return result

    def send(
        self,
        method: str,
        params: dict | None = None,
        *,
        session_id: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> dict:
        with self._cond:
            self._next_id += 1
            msg_id = self._next_id
        payload = {'id': msg_id, 'method': method, 'params': params or {}}
        if session_id:
            payload['sessionId'] = session_id
        data = json.dumps(payload).encode('utf-8') + b'\0'
        if self._wfd is None:
            raise RuntimeError(f'CDP pipe is closed for {method}')
        try:
            os.write(self._wfd, data)
        except OSError as exc:
            rc = self._exit_code(wait=0.2)
            snippet = self._stderr_snippet(wait_eof=0.2)
            detail = f'\n{snippet}' if snippet else ''
            raise RuntimeError(
                f'CDP write failed for {method} (rc={rc}): {exc}{detail}'
            ) from exc
        deadline = time.monotonic() + timeout
        timed_out = False
        exited_at = None
        with self._cond:
            while msg_id not in self._pending and not self._closed:
                if self.proc.poll() is not None:
                    if exited_at is None:
                        exited_at = time.monotonic()
                    elif time.monotonic() - exited_at >= 0.25:
                        break
                rem = deadline - time.monotonic()
                if rem <= 0:
                    timed_out = True
                    break
                self._cond.wait(min(rem, 0.05 if exited_at is not None else 0.25))
            reply = self._pending.pop(msg_id, None)
        if reply is None:
            rc = self._exit_code(wait=0.2 if (self._closed or not timed_out) else 0.0)
            snippet = self._stderr_snippet(wait_eof=0.2 if (rc is not None or self._closed) else 0.0)
            detail = f'\n{snippet}' if snippet else ''
            if timed_out and rc is None and not self._closed:
                raise RuntimeError(
                    f'CDP timeout waiting for {method} after {timeout:.1f}s (rc={rc}){detail}'
                )
            reason = 'Chromium exited' if rc is not None else 'CDP pipe closed'
            raise RuntimeError(f'{reason} while waiting for {method} (rc={rc}){detail}')
        if 'error' in reply:
            raise RuntimeError(f'CDP error for {method}: {reply["error"]}')
        return reply.get('result', {})

    def wait_event(self, predicate, timeout: float = DEFAULT_TIMEOUT) -> dict:
        deadline = time.monotonic() + timeout
        with self._cond:
            while True:
                for ev in self.events:
                    if predicate(ev):
                        return ev
                rem = deadline - time.monotonic()
                if self._closed or self.proc.poll() is not None or rem <= 0:
                    break
                self._cond.wait(min(rem, 0.25))
        rc = self.proc.poll()
        snippet = self._stderr_snippet(wait_eof=0.2 if (rc is not None or self._closed) else 0.0)
        detail = f'\n{snippet}' if snippet else ''
        raise RuntimeError(f'Timed out waiting for expected CDP event (rc={rc}){detail}')

    def close(self):
        closed_cleanly = False
        if self._ready and self.proc.poll() is None and not self._closed:
            try:
                self.send('Browser.close', timeout=5.0)
                closed_cleanly = True
            except Exception:
                pass
        if not closed_cleanly and self.proc.poll() is None:
            self.proc.terminate()
        try:
            self.proc.wait(timeout=10 if closed_cleanly else 2)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)
        self._stop_event.set()
        if self._stop_w is not None:
            try:
                os.write(self._stop_w, b'x')
            except OSError:
                pass
        for thread in (self._reader, self._stderr_reader):
            if thread.is_alive():
                thread.join(timeout=2.0)
        if not self._reader.is_alive() and not self._stderr_reader.is_alive():
            if self.proc.stderr is not None:
                try:
                    self.proc.stderr.close()
                except OSError:
                    pass
            for attr in ('_wfd', '_rfd', '_stop_r', '_stop_w'):
                fd = getattr(self, attr)
                if fd is not None:
                    setattr(self, attr, None)
                    try:
                        os.close(fd)
                    except OSError:
                        pass


def _prove_save_page_as() -> int:
    """Real-Chromium proof for #429 (c1, c2, c3 and temp-context download events)."""
    candidates = [
        '/opt/google/chrome/chrome',
        '/usr/lib/chromium/chromium',
        shutil.which('google-chrome') or '',
        shutil.which('chromium') or '',
    ]
    chrome = next((c for c in candidates if c and os.access(c, os.X_OK)), None)
    if not chrome:
        raise SystemExit('google-chrome / chromium binary not found')

    policy_paths = (
        pathlib.Path('/etc/opt/chrome/policies/managed/om-test-429.json'),
        pathlib.Path('/etc/chromium/policies/managed/om-test-429.json'),
    )
    policy_json = json.dumps({'URLBlocklist': ['file://*']})

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            if self.path == '/probe.txt':
                body = b'download-event-ok\n'
                self.send_response(200)
                self.send_header('Content-Type', 'text/plain; charset=utf-8')
                self.send_header('Content-Disposition', 'attachment; filename="probe.txt"')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            body = (
                b'<!doctype html><html><head><title>PageAsProbe</title></head>'
                b'<body><h1>Page As Probe</h1>'
                b'<a id="dl" href="/probe.txt" download="probe.txt">Download</a>'
                b'</body></html>'
            )
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    port = server.server_address[1]
    page_url = f'http://127.0.0.1:{port}/'
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = pathlib.Path(tmp)
        policy_src = tmp_path / 'policy.json'
        policy_src.write_text(policy_json, encoding='utf-8')
        sentinel = tmp_path / 'local-secret.txt'
        sentinel.write_text('OM_LOCAL_FILE_SENTINEL_429', encoding='utf-8')

        for p in policy_paths:
            subprocess.run(['sudo', 'install', '-D', '-m', '644', str(policy_src), str(p)], check=True)
        xvfb, display = _start_xvfb()
        wm = None
        try:
            xenv = dict(os.environ, DISPLAY=display)
            wm = subprocess.Popen(['openbox'], env=xenv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(0.5)

            def run_case(name: str, setup_fn, *, expect_dialog: bool, after_fn=None):
                case_dir = tmp_path / name
                profile = case_dir / 'profile'
                downloads = case_dir / 'downloads'
                (profile / 'Default').mkdir(parents=True)
                downloads.mkdir(parents=True)
                (profile / 'Default' / 'Preferences').write_text(json.dumps({
                    'download': {
                        'default_directory': str(downloads),
                        'prompt_for_download': False,
                        'directory_upgrade': True,
                    },
                    'savefile': {'default_directory': str(downloads)},
                }), encoding='utf-8')
                argv = [
                    chrome,
                    f'--user-data-dir={profile}',
                    '--profile-directory=Default',
                    '--no-first-run',
                    '--no-default-browser-check',
                    '--password-store=basic',
                    '--disable-dev-shm-usage',
                    '--disable-gpu',
                    '--no-sandbox',
                    '--remote-debugging-pipe',
                    '--window-size=1200,800',
                    page_url,
                ]
                cdp = _PipeCDP(argv, xenv)
                try:
                    cdp.wait_ready()
                    page_id = None
                    deadline = time.monotonic() + 15.0
                    while time.monotonic() < deadline:
                        targets = cdp.send('Target.getTargets').get('targetInfos', [])
                        for t in targets:
                            if t.get('type') == 'page' and t.get('url', '').startswith(page_url):
                                page_id = t['targetId']
                                break
                        if page_id:
                            break
                        time.sleep(0.2)
                    if not page_id:
                        raise RuntimeError(f'{name}: page target did not appear')
                    page_sid = cdp.send('Target.attachToTarget', {'targetId': page_id, 'flatten': True})['sessionId']
                    deadline = time.monotonic() + 15.0
                    while time.monotonic() < deadline:
                        ev = cdp.send('Runtime.evaluate', {
                            'expression': 'document.readyState + ":" + document.title',
                            'returnByValue': True,
                        }, session_id=page_sid)
                        if ev.get('result', {}).get('value') == 'complete:PageAsProbe':
                            break
                        time.sleep(0.2)
                    else:
                        raise RuntimeError(f'{name}: fixture page did not finish loading')

                    if setup_fn:
                        setup_fn(cdp, page_sid, downloads)

                    # Focus Chrome window and trigger Save page as (Ctrl+S).
                    subprocess.run(['xdotool', 'mousemove', '600', '400', 'click', '1'], env=xenv, check=True)
                    time.sleep(0.2)
                    subprocess.run(['xdotool', 'key', '--clearmodifiers', 'ctrl+s'], env=xenv, check=True)

                    if not expect_dialog:
                        end = time.monotonic() + 4.0
                        while time.monotonic() < end:
                            wins = _find_save_dialog(xenv)
                            if wins:
                                raise RuntimeError(f'{name}: unexpected Save dialog opened: {wins}')
                            time.sleep(0.25)
                        htmls = list(downloads.glob('*.htm*'))
                        if htmls:
                            raise RuntimeError(f'{name}: unexpected saved HTML file: {htmls}')
                        print(f'SAVE_PAGE_AS {name}: OK (no dialog, no file)')
                    else:
                        end = time.monotonic() + 8.0
                        wins = []
                        while time.monotonic() < end:
                            wins = _find_save_dialog(xenv)
                            if wins:
                                break
                            time.sleep(0.2)
                        if not wins:
                            raise RuntimeError(f'{name}: Save dialog did not open after Ctrl+S')
                        subprocess.run(['xdotool', 'windowactivate', '--sync', wins[-1]], env=xenv, check=True)
                        time.sleep(0.3)
                        # Omit --window so xdotool uses XTest instead of XSendEvent (GTK ignores synthetic XSendEvent keys).
                        subprocess.run(['xdotool', 'key', '--clearmodifiers', 'Return'], env=xenv, check=True)
                        saved = None
                        end = time.monotonic() + 10.0
                        while time.monotonic() < end:
                            for p in downloads.glob('*.htm*'):
                                text = p.read_text(encoding='utf-8', errors='replace')
                                if 'Page As Probe' in text:
                                    saved = p
                                    break
                            if saved:
                                break
                            time.sleep(0.25)
                        if not saved:
                            raise RuntimeError(f'{name}: saved HTML did not arrive in {downloads}: {list(downloads.iterdir())}')
                        print(f'SAVE_PAGE_AS {name}: OK (dialog opened, saved {saved.name})')

                    if after_fn:
                        after_fn(cdp, page_sid, downloads)
                finally:
                    cdp.close()

            # Case 1 (negative control): calling Browser.setDownloadBehavior on default context kills Save page as.
            run_case(
                'case1_default_setDownloadBehavior',
                lambda cdp, _sid, _dl: cdp.send('Browser.setDownloadBehavior', {
                    'behavior': 'default', 'eventsEnabled': True,
                }),
                expect_dialog=False,
            )

            # Case 2 (c1 proof — switches ONLY that one thing): without it, Save page as opens and saves even with file://* blocked.
            run_case('case2_without_setDownloadBehavior', None, expect_dialog=True)

            # Case 3 (fix proof): arm download events via temporary OTR context, verify default-profile events,
            # denied temp-context downloads, working Save page as, and blocked file://*.
            def setup_temp_context(cdp, page_sid, downloads):
                ctrl_sid = cdp.send('Target.attachToBrowserTarget')['sessionId']
                ctx_id = cdp.send('Target.createBrowserContext', {'disposeOnDetach': True}, session_id=ctrl_sid)['browserContextId']
                try:
                    cdp.send('Browser.setDownloadBehavior', {
                        'behavior': 'deny', 'browserContextId': ctx_id, 'eventsEnabled': True,
                    }, session_id=ctrl_sid)
                finally:
                    cdp.send('Target.disposeBrowserContext', {'browserContextId': ctx_id}, session_id=ctrl_sid)

                # 3a: Default-profile download still emits Browser.downloadWillBegin and Browser.downloadProgress.
                cdp.send('Runtime.evaluate', {'expression': 'document.getElementById("dl").click()'}, session_id=page_sid)
                begun = cdp.wait_event(
                    lambda ev: ev.get('sessionId') == ctrl_sid and ev.get('method') == 'Browser.downloadWillBegin',
                    timeout=15.0,
                )
                guid = begun['params']['guid']
                cdp.wait_event(
                    lambda ev: ev.get('sessionId') == ctrl_sid
                    and ev.get('method') == 'Browser.downloadProgress'
                    and ev['params'].get('guid') == guid
                    and ev['params'].get('state') == 'completed',
                    timeout=15.0,
                )
                probe_file = downloads / 'probe.txt'
                if not probe_file.is_file() or probe_file.read_text(encoding='utf-8') != 'download-event-ok\n':
                    raise RuntimeError(f'case3: default-profile download missing or wrong: {list(downloads.iterdir())}')
                print('SAVE_PAGE_AS case3_download_events: OK (Browser.downloadWillBegin + completed)')

                # 3b: Disposable context downloads stay denied.
                iso_ctx = cdp.send('Target.createBrowserContext', {'disposeOnDetach': True}, session_id=ctrl_sid)['browserContextId']
                try:
                    cdp.send('Browser.setDownloadBehavior', {
                        'behavior': 'deny', 'browserContextId': iso_ctx, 'eventsEnabled': True,
                    }, session_id=ctrl_sid)
                    iso_target = cdp.send('Target.createTarget', {
                        'url': page_url, 'browserContextId': iso_ctx,
                    }, session_id=ctrl_sid)['targetId']
                    iso_sid = cdp.send('Target.attachToTarget', {'targetId': iso_target, 'flatten': True})['sessionId']
                    deadline = time.monotonic() + 10.0
                    while time.monotonic() < deadline:
                        ev = cdp.send('Runtime.evaluate', {
                            'expression': 'document.readyState', 'returnByValue': True,
                        }, session_id=iso_sid)
                        if ev.get('result', {}).get('value') == 'complete':
                            break
                        time.sleep(0.2)
                    cdp.send('Runtime.evaluate', {'expression': 'document.getElementById("dl").click()'}, session_id=iso_sid)
                    iso_begun = cdp.wait_event(
                        lambda ev: ev.get('sessionId') == ctrl_sid
                        and ev.get('method') == 'Browser.downloadWillBegin'
                        and ev['params'].get('guid') != guid,
                        timeout=10.0,
                    )
                    iso_guid = iso_begun['params']['guid']
                    cdp.wait_event(
                        lambda ev: ev.get('sessionId') == ctrl_sid
                        and ev.get('method') == 'Browser.downloadProgress'
                        and ev['params'].get('guid') == iso_guid
                        and ev['params'].get('state') == 'canceled',
                        timeout=10.0,
                    )
                    print('SAVE_PAGE_AS case3_disposable_deny: OK (canceled)')
                finally:
                    cdp.send('Target.disposeBrowserContext', {'browserContextId': iso_ctx}, session_id=ctrl_sid)

            def check_file_blocked(cdp, page_sid, _downloads):
                cdp.send('Page.navigate', {'url': sentinel.as_uri()}, session_id=page_sid)
                time.sleep(1.0)
                ev = cdp.send('Runtime.evaluate', {
                    'expression': 'document.body ? document.body.innerText : ""',
                    'returnByValue': True,
                }, session_id=page_sid)
                body_text = ev.get('result', {}).get('value') or ''
                if 'OM_LOCAL_FILE_SENTINEL_429' in body_text:
                    raise RuntimeError('case3: file://* was NOT blocked by URLBlocklist!')
                print('SAVE_PAGE_AS case3_file_blocked: OK (file://* stayed blocked)')

            run_case(
                'case3_temp_context_arming',
                setup_temp_context,
                expect_dialog=True,
                after_fn=check_file_blocked,
            )
        finally:
            if wm is not None:
                wm.terminate()
                try:
                    wm.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    wm.kill()
            xvfb.terminate()
            try:
                xvfb.wait(timeout=10)
            except subprocess.TimeoutExpired:
                xvfb.kill()
            for p in policy_paths:
                subprocess.run(['sudo', 'rm', '-f', str(p)], check=False)
            server.shutdown()
    return 0


def main() -> int:
    if os.environ.get('GITHUB_ACTIONS') != 'true':
        raise SystemExit('tools/try-browser-file-dialog.py runs only in hosted GitHub Actions CI.')
    if '--save-page-as' in sys.argv[1:]:
        return _prove_save_page_as()
    sys.path.insert(0, str(ROOT / 'kit/lib'))
    import om_browser as B
    import om_browser_launch as L

    # 1. Check doctor/host-check ICNS verification + GdkPixbuf ICNS format.
    status = B.file_dialog_icon_loader_status()
    if status.get('ok') is not True or status.get('state') != 'ok':
        raise SystemExit(f'file_dialog_icon_loader_status failed: {status}')
    import gi
    gi.require_version('GdkPixbuf', '2.0')
    from gi.repository import GdkPixbuf
    icns_fmts = [f for f in GdkPixbuf.Pixbuf.get_formats() if f.get_name() == 'icns']
    if not icns_fmts:
        raise SystemExit('gdk-pixbuf2 no longer exposes built-in icns format')
    print('1. ICNS loader check OK:', status)

    env_a2 = None

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = pathlib.Path(tmp)
        L.RUNTIME = tmp_path
        L.ensure_gtk_icns_theme()
        env_a2 = L.chromium_env()
        pdf = tmp_path / 'sample.pdf'
        png = tmp_path / 'sample.png'
        docx = tmp_path / 'sample.docx'
        svg = tmp_path / 'sample.svg'
        pdf.write_bytes(b'%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n')
        png.write_bytes(b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde')
        docx.write_bytes(b'PK\x03\x04\x14\x00\x00\x00\x00\x00')
        svg.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16"></svg>', encoding='utf-8')

        # 2. MIME types for .pdf, .png, .docx must be identical with and without prepended XDG_DATA_DIRS.
        base_env = {'PATH': '/usr/bin', 'XDG_DATA_DIRS': '/usr/local/share:/usr/share'}
        with_env = {'PATH': '/usr/bin', 'XDG_DATA_DIRS': env_a2['XDG_DATA_DIRS']}
        m_base = json.loads(subprocess.check_output(
            [sys.executable, '-I', '-c', MIME_PROBE, str(pdf), str(png), str(docx)], env=base_env, text=True))
        m_with = json.loads(subprocess.check_output(
            [sys.executable, '-I', '-c', MIME_PROBE, str(pdf), str(png), str(docx)], env=with_env, text=True))
        if m_base != m_with:
            raise SystemExit(f'MIME types changed with prepended XDG_DATA_DIRS: base={m_base} with={m_with}')
        expected = {
            'pdf': 'application/pdf',
            'png': 'image/png',
            'docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        }
        if m_with != expected:
            raise SystemExit(f'Unexpected MIME types: got={m_with} expected={expected}')
        print('2. MIME equivalence OK:', m_with)

        # 3 & 4. Virtual screen + negative control + positive proof.
        xvfb = subprocess.Popen(['Xvfb', ':99', '-screen', '0', '1280x800x24'],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            time.sleep(0.5)
            neg_env = {'PATH': '/usr/bin', 'DISPLAY': ':99', 'HOME': tmp,
                       'XDG_DATA_DIRS': '/usr/local/share:/usr/share', 'XDG_CONFIG_DIRS': '/etc/xdg'}
            neg = subprocess.run([sys.executable, '-I', '-c', DIALOG_PROBE, tmp],
                                 env=neg_env, capture_output=True, text=True, timeout=30)
            if neg.returncode == 0 or 'ensure_surface_for_gicon' not in neg.stderr:
                raise SystemExit(
                    f'Negative control did not reproduce #420 crash (rc={neg.returncode}):\n{neg.stderr}')
            print('3. Negative control OK (reproduced SIGABRT in ensure_surface_for_gicon, rc=' + str(neg.returncode) + ')')

            pos_env = {
                'PATH': '/usr/bin',
                'DISPLAY': ':99',
                'HOME': tmp,
                'XDG_CONFIG_DIRS': env_a2['XDG_CONFIG_DIRS'],
                'XDG_DATA_DIRS': env_a2['XDG_DATA_DIRS'],
                'G_RESOURCE_OVERLAYS': env_a2['G_RESOURCE_OVERLAYS'],
            }
            pos = subprocess.run([sys.executable, '-I', '-c', DIALOG_PROBE, tmp],
                                 env=pos_env, capture_output=True, text=True, timeout=30)
            if pos.returncode != 0 or 'GTK3_A2_OK' not in pos.stdout:
                raise SystemExit(
                    f'Positive proof failed (rc={pos.returncode}):\nSTDOUT:\n{pos.stdout}\nSTDERR:\n{pos.stderr}')
            print('4. Positive proof OK:', pos.stdout.strip())
        finally:
            xvfb.terminate()
            xvfb.wait(timeout=10)
    return 0


if __name__ == '__main__':
    sys.exit(main())
