"""One bounded secrets request; authenticate kernel sender, never execute commands.

Two sockets start this program (Accept=yes, one instance per connection):

- /run/om-secrets/broker.sock (root:j3w1 0660): reviewed catalog aliases (get, runtime) for the owner's contexts and
  workers, the ordinary domains' vault.* operations, and the Password Manager's pm.* operations for the principals om_pm_api maps from the kernel: the owner,
  the OM Browser controller, Hermes's typed root steps (uid 0), admin agents, Orca and coding workers.
- /run/om-secrets/relay.sock (root:om-telegram 0660): the Telegram relay (uid om-telegram, in its own unit), which
  only records the owner's Telegram decision on a Default proposal (pm.confirm, channel telegram).

Every request on the broker socket first closes a certificate policy window that outlived om_pm_api.CERT_WINDOW_S
(the one file the broker writes outside its state folder, om_pm_api.CERT_WINDOW_FILE; PES #149 R12 c).

The third entry, `adopt`, is the om-pm-adopt.service oneshot: it adopts the bound Infisical environments into the
Password Manager's local store (om_password_manager.adopt) and serves no socket.
"""
from __future__ import annotations

import json
import os
import pathlib
import pwd
import resource
import select
import socket
import struct
import time

import om_password_manager as pm
import om_pm_api as api
import om_neighbour as ownership
import om_vault_api as vault_api
import om_vault
import om_secrets as s
from om_context import classify

SO_PEERPIDFD = 77  # Linux asm-generic/socket.h; unsupported kernels fail closed.
MAX_REQUEST = api.MAX_REQUEST
#: The most any request may hold (pm.import's file); each operation's own bound is om_pm_api.MAX_REQUEST_BY_OP.
MAX_RECEIVE = max(*api.MAX_REQUEST_BY_OP.values(), *vault_api.MAX_REQUEST_BY_OP.values())
RECEIVE_SECONDS = 10                 # total receive budget, including clients that drip one chunk at a time
#: get and runtime answers; a pm.* answer may reach om_pm_api.MAX_RESPONSE.
MAX_RESPONSE = 1024 * 1024
MAX_PM_RESPONSE = api.MAX_RESPONSE
MAX_VAULT_RESPONSE = vault_api.MAX_RESPONSE
OWNER = s.OWNER
RELAY_ACCOUNT = 'om-telegram'
OWNER_MODE = 'ORDINARY LOGIN SESSION — PRIVILEGES NOT TESTED'
#: OM Hermes's owner-level executor (owner.exec): a root-started om-admin unit with the owner's rights.
OWNER_AGENT_MODE = 'CE ADMIN AGENT — FULL OWNER PRIVILEGE'
OWNER_MODES = frozenset({OWNER_MODE, OWNER_AGENT_MODE})
RUNTIME_MODES = {OWNER_MODE, OWNER_AGENT_MODE, api.MODE_ORCA, api.MODE_ORCA_CONFINED, 'CE CODING SANDBOX'}
#: The OM Browser controller (om-browser-controller.service, NNP 1): CE's root-installed code in its own unit. It is
#: served the Password Manager only (owner_ui for the owner's private UI, controller for a login it performs), and
#: nothing else of the broker's. The browser itself (CE BROWSER) is served nothing.
CONTROLLER_MODE = api.MODE_CONTROLLER
SERVED_MODES = frozenset(RUNTIME_MODES | api.CONTROLLER_MODES)
#: The socket each mode of this program serves.
BROKER, RELAY = 'broker', 'relay'
# get and runtime: their exact request fields, the peer modes they serve, and the alias audiences each mode may
# resolve. The owner and the owner's executor reach every alias; Orca and coding workers reach coding aliases only.
# Native placements are not aliases, so they are never addressable here. The pm.* operations are om_pm_api's
# (OPERATIONS: fields and principals), checked in handle_pm and again in om_password_manager.serve.
CODING_ONLY = frozenset({s.CODING})
EVERY_AUDIENCE = frozenset({s.CODING, s.ADMIN})
OPERATIONS = {
    'get': {'fields': frozenset({'operation', 'alias', 'name'}), 'modes': frozenset(RUNTIME_MODES)},
    'runtime': {'fields': frozenset({'operation', 'alias'}), 'modes': frozenset(RUNTIME_MODES)},
}
#: Work after the answer (a confirmed Default's sync follow-up) stops this long before RuntimeMaxSec (90 s).
DEFERRED_SECONDS = 70


def audiences(mode) -> frozenset:
    return EVERY_AUDIENCE if mode in OWNER_MODES else CODING_ONLY


def facts(pid, uid, kind=BROKER):
    """The connector's kernel facts, or a refusal for a peer this socket never serves. On the broker socket: the
    owner's account in a served mode with the NoNewPrivileges that goes with it, or uid 0 in a governed root step
    (NNP 1, in its own place: Hermes's typed rows). On the relay socket: the om-telegram account in the relay's unit
    (NNP 1), and nothing else."""
    proc = pathlib.Path('/proc') / str(pid)
    status = dict(line.split(':',1) for line in (proc/'status').read_text().splitlines() if ':' in line)
    ids = [int(v) for v in status['Uid'].split()]
    nnp = int(status['NoNewPrivs'])
    cgroup = (proc/'cgroup').read_text().strip()
    if ids != [uid]*4:
        raise s.Refusal('Untrusted peer.')
    if kind == RELAY:
        mode = classify(cgroup, nnp, uid)
        if (uid != pwd.getpwnam(RELAY_ACCOUNT).pw_uid or mode != api.MODE_RELAY or nnp != 1
                or api.principal(mode, cgroup) != api.RELAY):
            raise s.Refusal('Only the Telegram relay is served here.')
    elif uid == 0:
        mode = classify(cgroup, nnp, uid)
        if mode != api.MODE_ROOT_STEP or nnp != 1 or api.principal(mode, cgroup) != api.HERMES:
            raise s.Refusal('Unknown or excluded root context.')
    else:
        if uid != pwd.getpwnam(OWNER).pw_uid:
            raise s.Refusal('Untrusted peer.')
        mode = classify(cgroup, nnp, uid)
        if mode == 'RESTRICTED / UNCLASSIFIED' and ownership.listed(cgroup):
            mode = api.MODE_NEIGHBOUR
        # Trusted Orca has owner OS authority but remains an agent at this API:
        # Default changes still need the owner's confirmation. This is cooperative,
        # since an agent that uses sudo can bypass any local store or policy.
        expected_nnp = 0 if mode in OWNER_MODES or mode == api.MODE_ORCA else 1
        if mode not in SERVED_MODES or nnp != expected_nnp:
            raise s.Refusal('Unknown or excluded peer context.')
        if mode in api.CONTROLLER_MODES and api.controller_instance(mode, cgroup) is None:
            raise s.Refusal('Controller instance does not match its unit.')
    return {'euid':uid, 'mode':mode, 'no_new_privileges':nnp, 'cgroup':cgroup}


class Peer:
    def __init__(self, conn, kind=BROKER):
        self.fd = -1
        self.kind = kind
        # SO_PEERPIDFD pins the original connector, without a pidfd_open numeric-PID race.
        self.fd = conn.getsockopt(socket.SOL_SOCKET, SO_PEERPIDFD)
        os.set_inheritable(self.fd, False)
        try:
            self.credentials = struct.unpack('3i', conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            self.poller = select.poll()
            self.poller.register(self.fd, select.POLLIN)
            self.initial = facts(self.credentials[0], self.credentials[1], kind)
            self.check()
        except BaseException:
            self.close()
            raise

    def check(self):
        if self.poller.poll(0) or facts(self.credentials[0], self.credentials[1], self.kind) != self.initial \
                or self.poller.poll(0):
            raise s.Refusal('Peer exited or changed context.')

    def close(self):
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


def request_limit(op) -> int:
    if isinstance(op, str) and op.startswith('vault.'):
        return vault_api.MAX_REQUEST_BY_OP.get(op, vault_api.MAX_REQUEST)
    return api.MAX_REQUEST_BY_OP.get(op, api.MAX_REQUEST) if isinstance(op, str) else api.MAX_REQUEST


def receive(conn, peer, limit=MAX_RECEIVE, *, clock=time.monotonic):
    chunks = []
    total = 0
    deadline = clock() + RECEIVE_SECONDS
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            raise s.Refusal('Request receive deadline expired.')
        conn.settimeout(remaining)
        data, ancillary, flags, _ = conn.recvmsg(min(65536, limit + 1 - total), socket.CMSG_SPACE(12))
        if clock() >= deadline:
            raise s.Refusal('Request receive deadline expired.')
        if flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC):
            raise s.Refusal('Truncated request.')
        if not data:
            break
        # An inherited/passed descriptor cannot borrow its connector's owner context.
        if len(ancillary) != 1:
            raise s.Refusal('Missing or extra sender credentials.')
        level, kind, value = ancillary[0]
        if level != socket.SOL_SOCKET or kind != socket.SCM_CREDENTIALS or len(value) != 12:
            raise s.Refusal('Invalid sender credentials.')
        if struct.unpack('3i', value) != peer.credentials:
            raise s.Refusal('Sender differs from connector.')
        total += len(data)
        if total > limit:
            raise s.Refusal('Request exceeds limit.')
        chunks.append(data)
    peer.check()
    request = failed = None
    try:
        request = json.loads(b''.join(chunks), object_pairs_hook=s.no_duplicates)
    except ValueError:
        failed = True
    chunks = None
    # Outside the except: a pm.write request holds a value, and the JSONDecodeError (its .doc) stays behind.
    if failed:
        raise s.Refusal('Malformed request.')
    if total > request_limit(request.get('operation') if isinstance(request, dict) else None):
        raise s.Refusal('Request exceeds limit.')
    conn.settimeout(10)                      # receiving's remaining budget never shortens response transmission
    return request


def operation(request):
    op = request.get('operation') if isinstance(request, dict) else None
    return op, (OPERATIONS.get(op) if isinstance(op, str) else None)


def resolve(request, catalog, mode):
    op, spec = operation(request)
    if spec is None:
        raise s.Refusal('Unknown operation.')
    if set(request) != spec['fields']:
        raise s.Refusal('Unexpected request field.')
    if mode not in spec['modes']:
        raise s.Refusal('Operation not served to this context.')
    if not isinstance(request['alias'], str):
        raise s.Refusal('Invalid alias.')
    profile = catalog['aliases'].get(request['alias'])
    if profile is None:
        raise s.Refusal('Unknown alias.')
    if s.audience(profile) not in audiences(mode):
        raise s.Refusal('Admin-audience credentials are served to owner contexts only.')
    if op == 'get':
        if not isinstance(request['name'], str) or request['name'] not in profile['secrets']:
            raise s.Refusal('Unknown binding.')
        targets = {'value': profile['secrets'][request['name']]}
        # New alias readers share exact-target exclusions, including reserved names and co-bound credentials.
        if mode not in OWNER_MODES and s.protected_ordinary(catalog, targets['value']):
            raise s.Refusal('Protected credential is not an ordinary agent read.')
    else:
        if not profile['runtime']:
            raise s.Refusal('No reviewed runtime bindings.')
        targets = {variable: profile['secrets'][name] for variable,name in profile['runtime'].items()}
    for item in targets.values():
        s.eligible(item)
    return targets


def unit_of(cgroup) -> str | None:
    """The systemd unit or session scope a cgroup belongs to (its first .service or .scope), for the audit."""
    if not isinstance(cgroup, str):
        return None
    path = cgroup.strip().split('::', 1)[-1]
    return next((part for part in path.split('/') if part.endswith(('.service', '.scope'))), None)


def principal_of(request, peer):
    """The om_pm_api principal this peer is for this request, or None. The controller's on_behalf picks owner_ui or
    controller; every other on_behalf is an audit label."""
    on_behalf = request.get('on_behalf')
    if on_behalf is not None and not isinstance(on_behalf, str):
        return None
    return api.principal(peer.initial['mode'], peer.initial.get('cgroup'), on_behalf)


def admit_pm(request, peer):
    """The principal a pm.* request is served as, or a refusal: the principal from the kernel, then om_pm_api's
    operation table and exact fields, all before the catalog or the store is read."""
    op = request['operation']
    if peer.initial['mode'] == api.MODE_NEIGHBOUR and op not in (
            'pm.accounts', 'pm.fill', 'pm.totp', 'pm.login_result', 'pm.cert_check'):
        raise s.Coded('refused', 'Operation not served to this context.')
    spec = api.OPERATIONS.get(op)
    kind = getattr(peer, 'kind', BROKER)
    principal = principal_of(request, peer)
    if principal is None or spec is None:
        raise s.Coded('refused', 'Not served to this context.')
    # The relay is served on its own socket only, and only its Telegram confirmations; nothing else is served there.
    if (kind == RELAY) != (principal == api.RELAY):
        raise s.Coded('refused', 'Not served on this socket.')
    if kind == RELAY and (op != 'pm.confirm' or request.get('channel') != 'telegram'):
        raise s.Coded('refused', 'The relay records Telegram confirmations only.')
    required, optional, principals = spec
    if principal not in principals:
        raise s.Coded('refused', 'Operation not served to this context.')
    if op == 'pm.cert_window' and not api.certificate_window_allowed(peer.initial['mode'], peer.initial.get('cgroup')):
        raise s.Coded('refused', 'Certificate windows are served to the OM Browser controller only.')
    keys = set(request) - {'operation'}
    if not required <= keys or (optional is not None and keys - required - optional - api.COMMON_OPTIONAL):
        raise s.Coded('refused', 'Unexpected request field.')
    return principal


def handle_pm(request, peer, defer=None):
    """A pm.* request: admitted (admit_pm), then served from the local store (om_password_manager.serve). A refusal
    here is recorded in the audit like any other, without reading the catalog."""
    kind = getattr(peer, 'kind', BROKER)
    context = {'principal': principal_of(request, peer), 'mode': peer.initial['mode'],
               'unit': unit_of(peer.initial.get('cgroup')), 'socket': kind}
    instance = api.controller_instance(peer.initial['mode'], peer.initial.get('cgroup'))
    if instance is not None:
        context['instance'] = instance.name
    try:
        admit_pm(request, peer)
    except s.Coded as e:
        pm.audit_refusal(request, context, e.code)
        raise
    # The controller's startup barrier closes policy and retires permits only. Basic browsing must work before
    # vault configuration/adoption too; kernel admission and exact reset fields still run, and no vault is read.
    catalog = {} if request['operation'] == 'pm.cert_window' and request.get('state') == 'reset' \
        else s.checked_catalog(s.protected_json(s.CONFIG))
    result = pm.serve(request, catalog, context, peer.check, lambda: s.Client(catalog['endpoint']), defer)
    peer.check()
    return {'ok': True, 'result': result}


def handle_vault(request, peer):
    """Admit kernel principal and exact fields before reading the catalog, then serve ordinary domains."""
    principal = api.principal(peer.initial['mode'], peer.initial.get('cgroup'))
    spec = vault_api.OPERATIONS.get(request['operation'])
    if getattr(peer, 'kind', BROKER) != BROKER or spec is None or principal not in spec[2]:
        raise s.Coded('refused')
    required, optional, _ = spec
    fields = set(request) - {'operation'}
    if not required <= fields or fields - required - optional - vault_api.COMMON_OPTIONAL:
        raise s.Coded('refused')
    catalog = s.checked_catalog(s.protected_json(s.CONFIG))
    context = {'principal': principal, 'mode': peer.initial['mode'],
               'unit': unit_of(peer.initial.get('cgroup')), 'socket': BROKER}
    result = om_vault.serve(request, catalog, context, peer.check, lambda: s.Client(catalog['endpoint']))
    failed = False
    try:
        peer.check()
    except Exception:
        if request['operation'] not in ('vault.create', 'vault.set', 'vault.delete', 'vault.restore'):
            raise
        failed = True
    if failed:
        om_vault.uncertain_receipt(result)
        raise s.Coded('unknown_outcome')
    return {'ok': True, 'result': result}


def handle(request, peer, defer=None):
    peer.check()
    op, spec = operation(request)
    if isinstance(op, str) and op.startswith('vault.'):
        return handle_vault(request, peer)
    if isinstance(op, str) and op.startswith('pm.'):
        return handle_pm(request, peer, defer)
    # Reject an operation this context is not served (restricted raw get) before even
    # reading catalog/authentication.
    if spec is not None and peer.initial['mode'] not in spec['modes']:
        raise s.Refusal('Operation not served to this context.')
    catalog = s.checked_catalog(s.protected_json(s.CONFIG))
    targets = resolve(request, catalog, peer.initial['mode'])
    peer.check()
    client = s.Client(catalog['endpoint'])
    values = {}
    for name,item in targets.items():
        peer.check()
        values[name] = client.fetch(item)
        if op == 'get' and peer.initial['mode'] not in OWNER_MODES and s.private_key_value(values[name]):
            raise s.Refusal('Private key material is not an ordinary agent read.')
    peer.check()
    return {'ok':True, 'values':values}


def failure(request, error) -> bytes:
    """The fixed failure answer, with exact nonsecret diagnostic fields for a guarded login."""
    pm_request = isinstance(request, dict) and isinstance(request.get('operation'), str) \
        and request['operation'].startswith(('pm.', 'vault.'))
    if pm_request and request['operation'].startswith('vault.'):
        code = error.code if isinstance(error, s.Coded) and error.code in vault_api.CODES else 'unavailable'
        return json.dumps({'ok': False, 'code': code}).encode('utf-8')
    if (pm_request and request['operation'] == 'pm.fill' and request.get('browser_login') is True
            and request.get('field') == 'PASSWORD'
            and isinstance(error, s.LoginFailedBefore)):
        detail = api.login_failure_details(error.entry, error.at)
        if detail is not None:
            return json.dumps({'ok': False, 'code': error.code, **detail}).encode('utf-8')
    if pm_request and isinstance(error, s.Coded) and error.code in s.CODES:
        return json.dumps({'ok': False, 'code': error.code}).encode('utf-8')
    return b'{"ok":false}'


def answer(request, result) -> bytes:
    """The answer's bytes within its bound: compact UTF-8 for pm.*, the 4.4 form for get and runtime."""
    pm_request = isinstance(request, dict) and str(request.get('operation', '')).startswith(('pm.', 'vault.'))
    if pm_request:
        payload = json.dumps(result, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        limit = MAX_VAULT_RESPONSE if request['operation'].startswith('vault.') else MAX_PM_RESPONSE
    else:
        payload = json.dumps(result).encode('utf-8')
        limit = MAX_RESPONSE
    if len(payload) > limit:
        raise s.Coded('too_large', 'Response exceeds limit.')
    return payload


def run_deferred(defer, deadline):
    """After the answer: each deferred step with a check that stops it at the deadline; failures stay recorded by
    the step itself and are never raised."""
    def check():
        if time.monotonic() >= deadline:
            raise s.Coded('unavailable', 'Out of time.')
    for step in defer:
        try:
            step(check)
        except Exception:
            pass


def close_expired_window():
    """A certificate policy window older than om_pm_api.CERT_WINDOW_S is closed by the next broker request of any
    kind, before it is read (om_password_manager.expire_window: one stat while none is open). Never fails the
    request: a window it could not close is closed by a later one."""
    try:
        pm.expire_window()
    except Exception:
        pass


def detach_stdio():
    """systemd passed the connection as stdin and stdout: point both at /dev/null, so nothing of this instance holds
    the connection while deferred work runs."""
    devnull = os.open(os.devnull, os.O_RDWR | os.O_CLOEXEC)
    try:
        os.dup2(devnull, 0)
        os.dup2(devnull, 1)
    finally:
        os.close(devnull)


def release(conn):
    """End the conversation before deferred work: shutdown() ends the socket for every descriptor that shares it (the
    client sees the end of the answer at once), then stdin and stdout let go of it."""
    try:
        conn.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    detach_stdio()


def serve(kind=BROKER):
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    started = time.monotonic()
    peer = None
    conn = None
    request = None
    defer = []
    handled = False
    write_receipt = None
    try:
        if os.geteuid() != 0:
            return 3
        if kind == BROKER:
            close_expired_window()
        conn = socket.socket(fileno=os.dup(0))
        conn.settimeout(10)
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
        peer = Peer(conn, kind)
        request = receive(conn, peer, MAX_RECEIVE if kind == BROKER else api.MAX_REQUEST_BY_OP['pm.confirm'])
        result = handle(request, peer, defer)
        handled = True
        if request.get('operation') in ('vault.create', 'vault.set', 'vault.delete', 'vault.restore'):
            write_receipt = result['result']
        payload = answer(request, result)
        result = None
        peer.check()
        conn.settimeout(10)                 # each response gets the original full send budget
        conn.sendall(payload)
        payload = None
    except Exception as e:
        # Work a refused request deferred is dropped; work an applied one deferred (its answer lost) still runs,
        # because what it follows up is already committed.
        if not handled:
            defer = []
        if write_receipt is not None:
            om_vault.uncertain_receipt(write_receipt)
            e = s.Coded('unknown_outcome')
        if conn is not None:
            try:
                conn.settimeout(10)         # receive failures must not inherit a fractional receive budget
                conn.sendall(failure(request, e))
            except OSError:
                pass
    finally:
        request = None
        if peer is not None:
            peer.close()
        if conn is not None:
            if defer:
                release(conn)
            conn.close()
    if defer:
        run_deferred(defer, started + DEFERRED_SECONDS)
    return 0


def window_guard():
    """om-browser-cert-window.service: the certificate policy window's own deadline (PR B review B6), as root."""
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if os.geteuid() != 0:
        return 3
    return pm.window_guard()


def sync_notes():
    """The release's note pass as root (om_password_manager.sync_notes): counts on stdout, never a value. Exit 0 when
    every note is in Infisical, 1 when some are not, 3 when it could not run."""
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    try:
        if os.geteuid() != 0:
            raise s.Coded('refused')
        catalog = s.checked_catalog(s.protected_json(s.CONFIG))
        counts = pm.sync_notes(catalog, lambda: s.Client(catalog['endpoint']))
    except Exception as e:
        code = e.code if isinstance(e, s.Coded) else 'refused'
        print(json.dumps({'notes': 'refused', 'code': code}))
        return 3
    print(json.dumps({'notes': 'ran', **counts}))
    return 1 if counts['failed'] else 0


def adopt():
    """om-pm-adopt.service: one adoption run as root, then a summary without values on stdout. Exit 0 when it ran
    (complete or incomplete, as the store records), 3 when it was refused (not configured, not bound, a store that is
    missing, corrupt or newer)."""
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if os.geteuid() != 0:
        print(json.dumps({'adoption': 'refused', 'code': 'refused'}))
        return 3
    code = None
    try:
        catalog = s.checked_catalog(s.protected_json(s.CONFIG))
        summary = pm.adopt(catalog, lambda: s.Client(catalog['endpoint']))
    except s.Coded as e:
        code = e.code
    except FileNotFoundError:
        code = 'not_bound'
    except Exception:
        code = 'refused'
    if code is not None:
        print(json.dumps({'adoption': 'refused', 'code': code}))
        return 3
    print(json.dumps({'adoption': 'ran', **summary}))
    return 0
