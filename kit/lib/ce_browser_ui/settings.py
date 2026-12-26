"""/etc/ce-dev/browser-ui.json: who the private UI serves, at which origin, and who may frame it.

The file is root's, mode 0644, written by `omctl host browser viewer enable apply` and editable by the
owner. The UI reads it (fail closed: an absent, foreign-owned, writable-by-others or malformed file refuses
every request) and the viewer command writes it.

    {"schema_version": 1,
     "owner_login": "owner@example.com",          # Tailscale-User-Login of the one person served
     "origin": "https://forge.tailnet.ts.net",   # the Tailscale Serve origin (port 443: none shown)
     "port": 443,                                  # the tailnet HTTPS port Tailscale Serve listens on
     "frame_ancestors": [],                        # origins allowed to frame the UI; empty = none
     "self_addresses": ["198.51.100.10", "fd7a:115c:a1e0::1", "127.0.0.1", "::1"],
                                                   # this machine's own addresses (enable records them)
     "refused_peers": {"ce-edge": ["198.51.100.16", "fd7a:115c:a1e0::2"]},
                                                   # the kit's other machines and their addresses (enable too)
     "names": ["dev.example.com"]}               # optional: the private name, served beside the origin

`self_addresses` are this machine's own tailnet addresses and loopback. Tailscale Serve names the owner for a
connection that comes from this machine itself (its node is the owner's), so a request whose Serve client address is
one of them is refused: an agent on dev is never the owner to the UI (FINALB-4). The UI adds the addresses it reads
at start; an empty list refuses every request. These and `refused_peers` are a second line: for every request the UI
also asks `tailscale whois` which node the address is now, and refuses the kit's machines by name (VIEWER2-2).

`refused_peers` names ce-edge and any additional explicitly refused peers, each with the tailnet addresses
`enable` found for it (none while it is not on the tailnet). Dev can reach ce-edge over SSH, and a request from edge
would carry the owner's login. Requests from the recorded addresses are refused like requests from this machine.
The UI adds the addresses those names have when it starts and every minute after. It serves nothing unless ce-edge
is named (KIT_PEERS). Dynamic address discovery matches the exact host name or first DNS label.

`origin` is where the UI is served now and the only origin it answers through Tailscale Serve; `port` is where `enable`
maps it. After the owner changes only `port`, the two disagree until the next enable, which maps the new port and moves
`origin` there: the UI keeps answering at the old origin meanwhile, through the old mapping.

`names` optionally enables dev.example.com on the instance's fixed port. In that mode `origin`
identifies the Tailscale mapping. Sessions are bound to the served origin.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import pathlib
import re
import stat
import typing

import ce_browser_instances as instances

PATH = pathlib.Path('/etc/ce-dev/browser-ui.json')
#: The uid that must own the file; tests point it at themselves.
OWNER_UID = 0
DEFAULT_PORT = 443
KEYS = ('schema_version', 'owner_login', 'origin', 'port', 'frame_ancestors', 'self_addresses', 'refused_peers')
#: Keys a file may also have; absent is the same as empty.
OPTIONAL = ('names', 'cert_target')
#: The private names the viewer may be served at besides its ts.net origin: ce_core.VIEWER_NAME (the UI does not import
#: ce_core; tests/test_browser_viewer.py keeps the two equal). Only this machine's tailnet addresses answer for it.
PRIVATE_NAMES = (instances.UNIFIED_VIEWER_NAME,)
MAX_NAMES = 1
MAX_ANCESTORS = 8
MAX_ADDRESSES = 16
MAX_PEERS = 8
#: The kit's other machines, as ce_core.HOSTS names them (the UI does not import ce_core, which would join the
#: controller's restart map; tests/test_browser_viewer.py keeps the two equal). Settings must name each of them.
KIT_PEERS = ('ce-edge',)
#: Every machine of the kit, this one included (ce_core.HOSTS, kept equal by the same test): the UI never serves a
#: request whose source tailscale whois names as one of them.
KIT_MACHINES = ('forge',) + KIT_PEERS
PEER_NAME = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z')
#: Always this machine's own.
LOOPBACK = ('127.0.0.1', '::1')
_LABEL = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
HOST = re.compile(r'(?:' + _LABEL + r'\.)+' + _LABEL + r'\Z')
ORIGIN = re.compile(r'https://((?:' + _LABEL + r'\.)+' + _LABEL + r')(?::([1-9][0-9]{0,4}))?\Z')
LOGIN = re.compile(r'[^\s\x00-\x1f\x7f,;"\\]{1,320}\Z')


class Invalid(ValueError):
    """The settings are absent, unsafe or malformed; the message names what, never a secret (there is none)."""


def path_for(instance=None):
    instance = instances.resolve(instance)
    return PATH if instance.name == 'main' else instance.ui_settings


def origin_for(host: str, port: int) -> str:
    return 'https://' + host + ('' if port == 443 else ':' + str(port))


UNIFIED_MAIN_ORIGIN = origin_for(instances.UNIFIED_VIEWER_NAME, instances.MAIN.viewer_port)


def origin_port(origin: str) -> int:
    m = ORIGIN.match(origin)
    return int(m.group(2)) if m and m.group(2) else 443


def moving(doc) -> bool:
    """The owner changed `port` since the last enable: the UI is still served at `origin`, on its old port."""
    return bool(doc) and doc.get('origin') is not None and origin_port(doc['origin']) != doc.get('port')


def origin_host(origin: str) -> str:
    """host[:port] of an origin, as a Host header carries it."""
    return origin[len('https://'):]


def names(doc) -> list:
    """The private names of valid settings (empty when the file has none)."""
    return list((doc or {}).get('names') or [])


def origins(doc) -> list:
    """Use the private name on its listener, or the unnamed Serve origin."""
    if not doc or not doc.get('origin'):
        return []
    if names(doc):
        return [origin_for(instances.UNIFIED_VIEWER_NAME, origin_port(doc['origin']))]
    return [doc['origin']]


def checked_origin(value) -> str:
    if not isinstance(value, str):
        raise Invalid('an origin is a string')
    m = ORIGIN.match(value)
    if not m or (m.group(2) and not 1 <= int(m.group(2)) <= 65535) or m.group(2) == '443':
        raise Invalid('an origin is https://host or https://host:port, lower case, without a path')
    return value


def address(value):
    """An IP address as written in the settings and by Tailscale Serve, or None: an IPv4-mapped IPv6 address is its
    IPv4 address, and a zone is not an address of this machine's tailnet."""
    if not isinstance(value, str) or not value or len(value) > 64:
        return None
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return None
    if ip.version == 6 and ip.scope_id:
        return None
    if ip.version == 6 and ip.ipv4_mapped:
        return ip.ipv4_mapped
    return ip


def checked_addresses(value, key='self_addresses') -> list:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value) or len(value) > MAX_ADDRESSES \
            or len(set(value)) != len(value):
        raise Invalid(key + ' is a list of at most ' + str(MAX_ADDRESSES) + ' distinct addresses')
    for item in value:
        ip = address(item)
        if ip is None or str(ip) != item:
            raise Invalid(key + ' holds IP addresses as Python writes them (lower case, no zone)')
    return value


def checked_peers(value) -> dict:
    """{machine name: its addresses}: the kit's other machines, by their tailnet host name (one DNS label)."""
    if not isinstance(value, dict) or len(value) > MAX_PEERS:
        raise Invalid('refused_peers maps at most ' + str(MAX_PEERS) + ' machine names to their addresses')
    for name, addresses in value.items():
        if not PEER_NAME.match(name):
            raise Invalid('refused_peers names machines by one lower-case DNS label')
        checked_addresses(addresses, 'refused_peers[' + name + ']')
    return value


def peer_ips(status, name) -> list:
    """From tailscale status --json: the tailnet addresses of the peer whose host name, or the first label of whose
    DNS name, is exactly `name`; none when no such machine is on the tailnet. Only the name decides: another device of
    the owner is matched only if it carries that very name."""
    out = []
    for peer in (status.get('Peer') or {}).values():
        if not isinstance(peer, dict):
            continue
        label = str(peer.get('DNSName') or '').split('.')[0].lower()
        if peer.get('HostName') == name or label == name:
            out += [str(ip) for ip in (address(v) for v in peer.get('TailscaleIPs') or []) if ip is not None
                    and str(ip) not in out]
    return out


def peer_addresses(doc) -> dict:
    """{address: machine name} of every refused peer in valid settings."""
    return {a: name for name, addresses in (doc.get('refused_peers') or {}).items() for a in addresses}


def checked(doc, instance=None) -> dict:
    """The validated settings. owner_login and origin may be null only in a file enable has not finished."""
    if not isinstance(doc, dict) or not set(KEYS) <= set(doc) <= set(KEYS + OPTIONAL):
        raise Invalid('the keys are exactly ' + ', '.join(KEYS) + ', and optionally ' + ', '.join(OPTIONAL))
    if doc['schema_version'] != 1 or type(doc['schema_version']) is not int:
        raise Invalid('schema_version is 1')
    if doc['owner_login'] is not None and (not isinstance(doc['owner_login'], str)
                                           or not LOGIN.match(doc['owner_login'])):
        raise Invalid('owner_login is a Tailscale login name (no spaces or control characters)')
    if type(doc['port']) is not int or not 1 <= doc['port'] <= 65535:
        raise Invalid('port is a TCP port number')
    if doc['origin'] is not None:
        checked_origin(doc['origin'])
    ancestors = doc['frame_ancestors']
    if not isinstance(ancestors, list) or not all(isinstance(a, str) for a in ancestors) or len(ancestors) > MAX_ANCESTORS \
            or len(set(ancestors)) != len(ancestors):
        raise Invalid('frame_ancestors is a list of at most ' + str(MAX_ANCESTORS) + ' distinct origins')
    for origin in ancestors:
        checked_origin(origin)
    checked_addresses(doc['self_addresses'])
    checked_peers(doc['refused_peers'])
    if 'names' in doc:
        checked_names(doc['names'])
    if 'cert_target' in doc and doc['cert_target'] is not None:
        ct = doc['cert_target']
        if (not isinstance(ct, str) or not ct.startswith('/') or '..' in pathlib.Path(ct).parts
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in ct)):
            raise Invalid('cert_target must be a safe absolute directory path')
    if instance is not None:
        instance = instances.resolve(instance)
        if doc['origin'] is not None and not ORIGIN.match(doc['origin']).group(1).endswith('.ts.net'):
            raise Invalid('the fallback origin is this machine\'s tailnet DNS name')
        if instances.UNIFIED_VIEWER_NAME in names(doc) and (
                doc['port'] != instance.viewer_port
                or (doc['origin'] is not None and origin_port(doc['origin']) != instance.viewer_port)):
            raise Invalid('the unified private name uses the instance\'s registry port')
    return dict(doc)


def checked_names(value) -> list:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value) or len(value) > MAX_NAMES \
            or len(set(value)) != len(value):
        raise Invalid('names is a list of at most ' + str(MAX_NAMES) + ' distinct host names')
    for item in value:
        if item not in PRIVATE_NAMES:
            raise Invalid('names may hold only ' + ', '.join(PRIVATE_NAMES))
    return value


def default(owner_login=None, origin=None, port=DEFAULT_PORT) -> dict:
    return {'schema_version': 1, 'owner_login': owner_login, 'origin': origin, 'port': port, 'frame_ancestors': [],
            'self_addresses': [], 'refused_peers': {}}


def read(path=None, instance=None) -> dict:
    """The settings file, refused unless it is a regular file owned by OWNER_UID that nobody else may write."""
    return checked(_load(path), instance)


def read_earlier(path=None) -> dict:
    """A settings file an earlier enable wrote, before refused_peers: every key but that one, each valid. The UI never
    serves with it (read() refuses it); the viewer shows it as such, and enable adds refused_peers to it."""
    doc = _load(path)
    if not isinstance(doc, dict) or set(doc) != set(KEYS) - {'refused_peers'}:
        raise Invalid('not a settings file of an earlier enable')
    return checked(dict(doc, refused_peers={}))


def _load(path=None):
    path = pathlib.Path(path or PATH)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        raise Invalid(str(path) + ' is absent: run sudo omctl host browser viewer enable apply') from None
    except OSError as e:
        raise Invalid(str(path) + ' cannot be opened (' + type(e).__name__ + ')') from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise Invalid(str(path) + ' is not a regular file')
        if st.st_uid != OWNER_UID or st.st_mode & 0o022:
            raise Invalid(str(path) + ' must be root\'s and writable by root only')
        data = os.read(fd, 65536)
    finally:
        os.close(fd)
    try:
        return json.loads(data.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        raise Invalid(str(path) + ' is not valid JSON') from None


def render(doc) -> str:
    return json.dumps(checked(doc), indent=2) + '\n'


class FileIdentity(typing.NamedTuple):
    """Read-only trusted file identity for a settings path, independent of Source.current()."""

    dev: int
    ino: int
    mtime_ns: int
    ctime_ns: int
    size: int
    uid: int
    mode: int
    sha256: bytes

    def source_stamp(self) -> tuple:
        return (self.mtime_ns, self.size, self.ino, self.uid, self.mode)


def _read_file_proof(path=None):
    path = pathlib.Path(path or PATH)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != OWNER_UID or (st.st_mode & 0o022) or st.st_size > 65536:
            return None
        chunks = bytearray()
        while len(chunks) <= 65536:
            chunk = os.read(fd, 65537 - len(chunks))
            if not chunk:
                break
            chunks.extend(chunk)
        if len(chunks) != st.st_size:
            return None
        data = bytes(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)
    try:
        path_st = os.stat(path, follow_symlinks=False)
    except OSError:
        return None
    if (path_st.st_dev != st.st_dev or path_st.st_ino != st.st_ino
            or path_st.st_mtime_ns != st.st_mtime_ns or path_st.st_ctime_ns != st.st_ctime_ns
            or path_st.st_size != st.st_size or path_st.st_uid != st.st_uid or path_st.st_mode != st.st_mode):
        return None
    identity = FileIdentity(
        st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_uid, st.st_mode,
        hashlib.sha256(data).digest(),
    )
    return identity, data


def file_identity(path=None) -> FileIdentity | None:
    """Read-only trusted file identity for a settings path, or None when absent, non-regular, or unsafe.

    Does not read or mutate any Source cache.
    """
    proof = _read_file_proof(path)
    return None if proof is None else proof[0]


def read_checked_identity(path=None, instance=None) -> tuple[dict, FileIdentity] | None:
    """Validate a settings file read-only without touching Source and return (doc, FileIdentity) or None."""
    proof = _read_file_proof(path)
    if proof is None:
        return None
    identity, data = proof
    try:
        doc = checked(json.loads(data.decode('utf-8')), instance)
    except (UnicodeDecodeError, ValueError, Invalid):
        return None
    return doc, identity


class Source:
    """The settings the UI serves with: a fixed dict, or the file re-read whenever it changes on disk."""

    def __init__(self, fixed=None, path=None, instance=None):
        self.instance = instance
        self.fixed = checked(fixed, instance) if fixed is not None else None
        self.path = pathlib.Path(path or PATH)
        self.stamp = None
        self.cached = None
        self.error = None

    @classmethod
    def of(cls, value, instance=None):
        if isinstance(value, Source):
            return value if instance is None else cls(fixed=value.fixed, path=value.path, instance=instance)
        if isinstance(value, dict):
            return cls(fixed=value, instance=instance)
        return cls(path=value, instance=instance)

    def current(self) -> dict | None:
        """The settings, or None when they are unusable (self.error says why)."""
        if self.fixed is not None:
            return self.fixed
        try:
            st = os.stat(self.path, follow_symlinks=False)
            stamp = (st.st_mtime_ns, st.st_size, st.st_ino, st.st_uid, st.st_mode)
        except OSError:
            stamp = None
        if stamp != self.stamp or self.stamp is None:
            self.stamp = stamp
            try:
                self.cached, self.error = read(self.path, self.instance), None
            except Invalid as e:
                self.cached, self.error = None, str(e)
        return self.cached
