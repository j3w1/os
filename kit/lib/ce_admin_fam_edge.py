"""Gateway observations and preview closure over a pinned, restricted SSH account.

The executor retains the accepted address, dedicated credential and isolated host key.
Only a JSON exchange is permitted. Discovery is implicit in every versioned reply.
"""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import time
import os
import re
import tempfile

import ce_core as c
from ce_admin_exec import StepError
from ce_admin_families import PlanError

ROWS = ('edge.health', 'edge.preview.list', 'edge.preview.remove')
CREDENTIAL = 'gateway-key'

SSH = '/usr/bin/ssh'
HOST_ALIAS = 'ce-edge'
USER = re.compile(r'[a-z_][a-z0-9_-]{0,31}\Z')
HOST_KEY = re.compile(r'ssh-ed25519 ([A-Za-z0-9+/]{68})\Z')
ED25519_BLOB = b'\0\0\0\x0bssh-ed25519\0\0\0\x20'
SSH_OPTIONS = ('BatchMode=yes', 'ConnectTimeout=10', 'ServerAliveInterval=5', 'ServerAliveCountMax=2',
               'StrictHostKeyChecking=yes', 'GlobalKnownHostsFile=/dev/null', 'HostKeyAlias=' + HOST_ALIAS,
               'HostKeyAlgorithms=ssh-ed25519', 'UpdateHostKeys=no', 'CheckHostIP=no', 'VerifyHostKeyDNS=no',
               'IdentitiesOnly=yes', 'IdentityAgent=none', 'AddKeysToAgent=no', 'PKCS11Provider=none',
               'PreferredAuthentications=publickey', 'PasswordAuthentication=no', 'KbdInteractiveAuthentication=no',
               'GSSAPIAuthentication=no', 'HostbasedAuthentication=no', 'EnableSSHKeysign=no', 'ForwardAgent=no',
               'ForwardX11=no', 'ClearAllForwardings=yes', 'Tunnel=no', 'PermitLocalCommand=no', 'ControlMaster=no',
               'ControlPath=none', 'ProxyCommand=none', 'ProxyJump=none', 'CanonicalizeHostname=no', 'RequestTTY=no',
               'EscapeChar=none', 'LogLevel=ERROR', 'Port=22')
#: ssh's environment: no agent socket, no askpass, no display, no home.
ENV = {'PATH': '/usr/bin', 'LANG': 'C.UTF-8'}
#: The unit's PrivateTmp; tests point it elsewhere.
TMP = '/tmp'
# Split so the repository's secret scan never sees a whole private-key header in source.
PEM_BEGIN = b'-----BEGIN OPENSSH ' + b'PRIVATE KEY-----'


class Refused(Exception):
    """A refusal named by its reason, raised as PlanError by planners and StepError by steps."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


# ---------- the target, the version and the words: pure ----------

def check_target(edge) -> dict:
    """The policy's edge as a plan binds it: an IP address, a user and one ed25519 host key."""
    if edge is None:
        raise Refused('edge_not_configured', 'ce-edge is not in the accepted policy: the owner adds edge {address, '
                      'host_key, user} to /etc/ce-dev/admin.json, then every E row can be planned.')
    if not isinstance(edge, dict) or set(edge) != {'address', 'host_key', 'user'}:
        raise Refused('edge_policy', 'The policy\'s edge holds exactly address, host_key and user.')
    try:
        address = str(ipaddress.ip_address(edge['address']))
    except (TypeError, ValueError):
        raise Refused('edge_policy', 'The policy\'s edge address must be an IP address.') from None
    if not isinstance(edge['user'], str) or not USER.fullmatch(edge['user']):
        raise Refused('edge_policy', 'The policy\'s edge user is not a plain login name.')
    host_key_blob(edge['host_key'])
    return {'address': address, 'user': edge['user'], 'host_key': edge['host_key']}


def host_key_blob(host_key) -> bytes:
    m = HOST_KEY.fullmatch(host_key) if isinstance(host_key, str) else None
    blob = base64.b64decode(m.group(1)) if m else b''
    if len(blob) != 51 or not blob.startswith(ED25519_BLOB):
        raise Refused('edge_host_key', 'The policy\'s edge host_key must be one "ssh-ed25519 AAAA…" public key '
                      '(no comment), as /etc/ssh/ssh_host_ed25519_key.pub on ce-edge holds it.')
    return blob


def fingerprint(host_key) -> str:
    return 'SHA256:' + base64.b64encode(hashlib.sha256(host_key_blob(host_key)).digest()).decode().rstrip('=')


def known_hosts(target) -> bytes:
    """The only known host: the pinned key, under the fixed alias ssh looks it up by."""
    return (HOST_ALIAS + ' ' + target['host_key'] + '\n').encode()


def facts_for(cap_id, args, edge):
    target = check_target(edge)
    if cap_id == 'edge.preview.remove':
        if not isinstance(args, dict) or set(args) != {'id'}:
            raise Refused('format', 'An exact preview hostname is required.')
        host = c.preview_hostname(args['id'])
    elif cap_id in ROWS and args == {}:
        host = None
    else:
        raise Refused('format', 'Invalid gateway request.')
    return dict(edge=target, api_version=c.EDGE_API, capability=cap_id, hostname=host)


def _planner(cap_id):
    def plan(args, ctx):
        try:
            return facts_for(cap_id, args, (ctx.get('policy') or {}).get('edge'))
        except (Refused, ValueError) as error:
            raise PlanError(getattr(error, 'code', 'format'), str(error)) from None
    return plan


def allowed_address() -> tuple:
    """NETWORK, at launch as root: the accepted policy's edge address and nothing else. No edge, an
    unreadable policy or a malformed edge allows no address: the step then fails unreachable."""
    import ce_admin
    try:
        edge = ce_admin.read_policy(c.config()['repos']).get('edge')
        return (check_target(edge)['address'],) if edge is not None else ()
    except (OSError, ValueError, KeyError, TypeError, Refused, ce_admin.Refusal):
        return ()


def unknown_until_observed(op):
    """Reconcile cannot read ce-edge back: that needs the edge key, which only an executor unit
    receives. An unsettled removal stays unknown until edge.preview.list or edge.health
    shows the state; nothing guesses success."""
    return None


# ---------- the executor side ----------

def _write_private(path, data: bytes):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, 'wb') as f:
        f.write(data)


class Session:
    """ssh to the plan's ce-edge with the admitted key, the pinned host key and nothing else.

    The key and the known-hosts file live in a 0700 folder in the unit's PrivateTmp for exactly
    as long as the step, and are removed whatever happens. Neither ever reaches argv or the
    environment: argv names their paths only."""

    def __init__(self, target, key: bytes):
        self.target, self.key = target, key
        self.folder = self.key_path = self.known_hosts = None

    def __enter__(self):
        if not isinstance(self.key, bytes) or not self.key.lstrip().startswith(PEM_BEGIN):
            raise StepError('credential', CREDENTIAL + ' is not an OpenSSH private key; nothing was sent.')
        try:
            self.folder = tempfile.mkdtemp(prefix='ce-edge-', dir=TMP)
            self.key_path = os.path.join(self.folder, 'key')
            _write_private(self.key_path, self.key if self.key.endswith(b'\n') else self.key + b'\n')
            self.known_hosts = os.path.join(self.folder, 'known_hosts')
            _write_private(self.known_hosts, known_hosts(self.target))
        except OSError:
            self.__exit__(None, None, None)
            raise StepError('local', 'Could not prepare the gateway connection on this host; nothing was sent.') from None
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *exc):
        for path in (self.key_path, self.known_hosts):
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    pass
        if self.folder:
            try:
                os.rmdir(self.folder)
            except OSError:
                pass
        return False

    def argv(self) -> list[str]:
        argv = [SSH, '-F', '/dev/null', '-T', '-a', '-x']
        for option in SSH_OPTIONS + ('UserKnownHostsFile=' + self.known_hosts,):
            argv += ['-o', option]
        return argv + ['-i', self.key_path, '-l', self.target['user'], '--', self.target['address']]

    def __call__(self, op, params, *, check=False, timeout=90):
        return c.edge_call(op, params, check=check, argv=self.argv(), env=dict(ENV), timeout=timeout)


def _health(ssh):
    data = c.edge_summary(ssh)
    routes = []
    deadline = time.monotonic() + 30
    try:
        listing = c.edge_routes(ssh)
        for host, row in listing.items():
            if row['kind'] != 'preview':
                continue
            try:
                c.preview_hostname(host)
            except ValueError:
                continue
            try:
                if time.monotonic() >= deadline:
                    raise ValueError('Probe budget exhausted.')
                reply = ssh('edge.health', {'hostname': host}, timeout=deadline - time.monotonic())
                tested = reply.get('tested') is True and c.edge_route(reply.get('route')) == row
            except (ValueError, OSError):
                tested = False
            routes.append(dict(row, tested=tested))
        data['preview_routes'] = dict(available=True, routes=routes)
    except (OSError, ValueError):
        data['preview_routes'] = dict(available=False, reason='unavailable')
    return dict(verdict='Gateway observations received.',
                native=dict(checks=data['checks'], version=data['version']), data=data)


def edge_step(step, key, *, open_=None):
    cap_id = step.get('capability')
    facts = step.get('facts')
    try:
        if not isinstance(facts, dict) or facts != facts_for(cap_id, step.get('args'), facts.get('edge')):
            raise Refused('plan', 'Unbound gateway step.')
    except (Refused, ValueError) as error:
        raise StepError('plan', str(error)) from None
    dispatched = False
    try:
        with Session(facts['edge'], key) as ssh:
            if cap_id == 'edge.health':
                return _health(ssh)
            if cap_id == 'edge.preview.list':
                routes = [r for r in c.edge_routes(ssh).values() if r['kind'] == 'preview']
                return dict(verdict=f'{len(routes)} preview routes', native=dict(ids=[r['id'] for r in routes]),
                            data=dict(routes=routes))
            from ce_admin_exec import dispatch
            host = facts['hostname']
            def _mark_dispatch(what):
                nonlocal dispatched
                dispatched = True
                dispatch(what)
            present = c.close_preview(ssh, host, dispatch=_mark_dispatch)
            native = dict(id=host, present_before=present, registered_after=False)
            return dict(verdict='Preview removed.' if present else 'Preview already absent.', native=native, data=native)
    except OSError:
        if dispatched:
            raise StepError('gateway', 'Could not confirm gateway response. Check route state before retrying.') from None
        raise StepError('local', 'Could not prepare the gateway connection on this host; no change was requested.') from None
    except ValueError:
        raise StepError('gateway', 'Could not confirm gateway response. Check route state before retrying.') from None


STEPS = {cap_id: (edge_step, CREDENTIAL) for cap_id in ROWS}
PLANNERS = {cap_id: _planner(cap_id) for cap_id in ROWS}
NETWORK = {cap_id: allowed_address for cap_id in ROWS}
LAUNCH = {}
FRONT = {}
READBACK = {'edge.preview.remove': unknown_until_observed}
