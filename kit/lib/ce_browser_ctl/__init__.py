"""The OM Browser controller (j3w1/os#137): the one authority over the owner's browser.

ce-browser-controller.service runs it as j3w1 in ce-browser.slice. It is the only client of the
launcher's CDP socket, through exactly one engine child (kit/browser/engine), and it serves the
public API socket /run/ce-browser-api/control.sock, which root creates for it (socket activation):

    peers.py    who is connecting: SO_PEERCRED, the pinned pidfd and the cgroup, as a principal
    control.py  the control epoch, the lease, serialization, the owner's takeover and stop,
                credential flows
    engine.py   the engine child: JSON-RPC over stdio, restarts with backoff, connect_blocked
    policy.py   the reviewed tool allowlist, the CE tools, upload roots and raw-CDP refusals
    auth.py     authentication waits and the relay client (2FA codes, approvals)
    files.py    upload staging, download verification, extension folders and state files
    desktop.py  the private display: screenshots (xwd), input (xdotool), clipboard (xclip)
    journal.py  the bounded, nonsecret operations journal
    mcp.py      one MCP server per agent connection, in front of the engine's Playwright MCP
    server.py   the sockets, plain operations, status, and main()

It coordinates cooperating clients: it is not isolation against code running as the owner, which
can read the profile on disk (docs/site/BROWSER.md).
"""
from __future__ import annotations

import dataclasses
import pathlib
import ce_browser_instances as instances

VERSION = '1'
OWNER = 'j3w1'
HOME = pathlib.Path('/home') / OWNER
KIT = pathlib.Path(__file__).resolve().parents[2]


@dataclasses.dataclass
class Config:
    """Every path and limit the controller uses; tests point them at a temporary folder."""
    state: pathlib.Path = HOME / '.local/state/ce-browser'
    downloads: pathlib.Path = HOME / 'Downloads/ce-browser'
    home: pathlib.Path = HOME
    control_socket: pathlib.Path = pathlib.Path('/run/ce-browser-api/control.sock')
    cdp_endpoint: str = 'ws+unix:///run/ce-browser/cdp.sock:/devtools/browser'
    relay_socket: pathlib.Path = pathlib.Path('/run/ce-telegram/browser.sock')
    node: pathlib.Path = pathlib.Path('/usr/bin/node')
    engine: pathlib.Path = KIT / 'browser/engine/engine.js'
    engine_modules: pathlib.Path = HOME / '.npm-global/ce-browser-engine/current/node_modules'
    guide: pathlib.Path = KIT / 'browser/guide.md'
    display: str = ':47'
    xauthority: pathlib.Path = pathlib.Path('/run/ce-browser/xauth')
    #: Dependency injection for fixtures; production reads the fixed root-owned managed-policy window.
    cert_window_reader: object = None
    connect_timeout_ms: int = 15000
    #: Seconds an engine MCP tool call may take before its outcome counts as unknown (and, for an input
    #: call, the engine restarts, so a hung call cannot hold the input queue).
    tool_timeout: float = 150.0
    #: The owner's folders a principal may upload from (realpath inside one of them).
    upload_roots_owner: tuple = ('Downloads/ce-browser', 'dev', 'worktrees', 'evidence', 'archive',
                                 '.cache/ce-dev/tasks')
    upload_roots_hermes: tuple = ('Downloads/ce-browser',)
    #: Where unpacked extensions under development may be loaded from: the browser unit sees these.
    extension_roots: tuple = ('dev', 'worktrees')
    instance: instances.Instance = instances.MAIN
    phone: bool = False
    fold: object = None

    @classmethod
    def for_instance(cls, instance):
        """Bind a controller to its unit's instance. A request never supplies this choice."""
        instance = instances.resolve(instance)
        if instance == instances.MAIN:
            return cls()
        downloads = str(instance.downloads.relative_to(HOME))
        return cls(instance=instance, state=instance.state, downloads=instance.downloads,
                   control_socket=instance.control_socket,
                   cdp_endpoint='ws+unix://' + str(instance.runtime / 'cdp.sock') + ':/devtools/browser',
                   display=instance.display, xauthority=instance.runtime / 'xauth',
                   upload_roots_owner=(downloads, 'dev', 'worktrees', 'evidence', 'archive', '.cache/ce-dev/tasks'),
                   upload_roots_hermes=(downloads,))

    @property
    def uploads(self) -> pathlib.Path:
        """Staged copies of uploaded files: inside the downloads folder, which the browser unit can read."""
        return self.downloads / '.ce-uploads'

    @property
    def extension_copies(self) -> pathlib.Path:
        """The copies of agents' unpacked extensions the browser loads (files.stage_extension): the same place."""
        return self.downloads / '.ce-extensions'
