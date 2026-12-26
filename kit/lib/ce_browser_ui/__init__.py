"""OM Browser's private UI: the owner's view through Tailscale Serve or the TLS terminator (docs/site/BROWSER-UI.md).

The controller runs it in its own process:

    await ce_browser_ui.serve(ui_listen_socket, facade, settings)

- ui_listen_socket: systemd's /run/ce-browser-api/ui.sock or ui-tls.sock (root, 0600); the server also refuses
  any peer whose uid is not 0.
- facade: the controller acting as the authenticated owner (status, subscribe, takeover, resume, stop_agents,
  owner_has_control, downloads, download_path, accept_upload, auth_waits, submit_auth_input, pm_tree, pm_get,
  pm_write); every method is a coroutine, subscribe() an async iterator.
- settings: a dict, or None to read /etc/ce-dev/browser-ui.json and re-read it when it changes.
- transport: 'serve' (default) for ui.sock, or 'proxy' for the terminator's ui-tls.sock. The latter requires a
  PROXY v2 source and authority, refuses forwarded headers, and serves each configured origin with its own sessions.

Pages: / (the desktop through noVNC, status, Take control, Resume agent, Stop agents, authentication waits),
/files (downloads and uploads), /passwords (the Password Manager). /ws/vnc relays the desktop and forwards
input only while the owner holds control (rfb.py); /ws/events pushes status changes.
"""
from .settings import PATH as SETTINGS, Invalid, read as read_settings

__all__ = ['App', 'Assets', 'serve', 'SETTINGS', 'Invalid', 'read_settings']


def __getattr__(name):
    # The terminator needs settings alone. An import of this package must not load the UI,
    # its WebSocket/RFB parsers or any controller code into that root process.
    if name in ('App', 'Assets', 'serve'):
        from . import server
        return getattr(server, name)
    raise AttributeError(name)
