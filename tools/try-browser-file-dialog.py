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

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
PATHS = frozenset({
    'kit/lib/om_browser_launch.py',
    'kit/lib/om_browser.py',
    'kit/lib/om_release.py',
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
    """Run the Arch container trial when browser GTK/launcher/unit/CI files change."""
    return not paths or any(p in PATHS or p.startswith('kit/browser/gtk/') for p in paths)


def main() -> int:
    if os.environ.get('GITHUB_ACTIONS') != 'true':
        raise SystemExit('tools/try-browser-file-dialog.py runs only in hosted GitHub Actions CI.')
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
