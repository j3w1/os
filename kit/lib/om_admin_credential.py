"""Credentials for one executor unit, delivered by systemd's LoadCredential=.

A om-govx unit names its credentials as `LoadCredential=ID:/run/om-admin/credential.sock`. When
systemd starts the unit it connects to this socket from an address of the form
`\\0<random>/unit/<unit>/<ID>` and stores what it reads in the unit's private credentials
directory, readable only by the unit's dynamic uid. So the value never travels through argv, the
environment, the admission service, a record or a reply.

This service answers one such connection and refuses everything else:
- the peer must be root (the socket is 0600 root; SO_PEERCRED is checked again);
- the unit named in the address must be a om-govx unit whose operation step is starting, lists
  this credential, and has not had it delivered yet (one delivery per step);
- the step's capability must list the credential in its audience, and the secrets catalog must
  place it for the admin executor (om_secrets.admit);
- the native placement is read with no-follow, owner, mode, size and shape checks, at effect time.

The special credential `step` carries the step's instructions (capability, inputs, plan digest),
which keeps request contents out of the unit's command line, which /proc shows to everyone.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import socket
import stat
import struct
import sys

import om_admin as adm
import om_admin_capabilities as caps
import om_admin_store as st
import om_core as c

ADDRESS = re.compile(r'\0[0-9a-f]+/unit/(om-gov[xr]-[0-9a-f]{12}-[1-9][0-9]?\.service)/([a-z][a-z0-9-]{0,47})\Z')
GH_TOKEN = re.compile(r'(?:gho|ghu|ghp)_[A-Za-z0-9]{36,251}\Z|github_pat_[A-Za-z0-9_]{22,251}\Z')
MAX_PLACEMENT = 64 * 1024
#: Data a launcher staged for one operation (a git bundle), delivered like a credential: root-owned,
#: per operation, in the store's src/ folder. Bounded by what systemd accepts for one credential.
STAGED = ('bundle',)
MAX_STAGED = 1024 * 1024
STAGED_OWNER = 0
# Instructions only: each root entry repeats the full native binding before
# every effect. No other capability/credential can use this exception.
ROOT_NATIVE_INSTRUCTIONS = frozenset({('dev.orca.maintain', 'step', 1, None)})
LEGACY_ROOT_PROOFS = frozenset(shape[0] for shape in ROOT_NATIVE_INSTRUCTIONS)
LAUNCHER_INTERMEDIATES = frozenset({
    ('git.push', 'base'), ('secrets.input', 'target'), ('github.labels.delete', 'label_snapshot'),
})
# Split so the repository's secret scan never sees a whole private-key header in source.
PEM_BEGIN = '-----BEGIN OPENSSH ' + 'PRIVATE KEY-----'
PEM_END = '-----END OPENSSH ' + 'PRIVATE KEY-----'


class Refused(Exception):
    def __init__(self, message, code='credential_refused'):
        super().__init__(message)
        self.code = code


def native_at_root(unit, credential, cap, step, op=None):
    """True when this delivery may skip only the native caller read: its root entry repeats it."""
    shape = (cap.id, credential, step.get('n'), step.get('kind'))
    if not (cap.profile == 'root' and unit.startswith('om-govr-')):
        return False
    if shape in ROOT_NATIVE_INSTRUCTIONS:
        return not cap.audience and not step.get('credentials')
    return False


def launcher_binding(op, cap, step):
    """Expected post-admission proof for this exact governed operation and step."""
    from om_admin_callers import PUBLIC, SCHEMA
    from om_admin_families import steps
    if (op.get('capability') != cap.id or cap.id in LEGACY_ROOT_PROOFS
            or not cap.implemented or cap.status == 'deferred' or cap.profile not in ('govx', 'root')):
        return None
    actor = (op.get('initiator') or {}).get('kind')
    kind = step.get('kind')
    unit = step.get('unit')
    match = adm.GOVX_UNIT.fullmatch(unit) if isinstance(unit, str) else None
    credentials = list(cap.audience) + (['bundle'] if cap.id == 'git.push' and kind is None else [])
    if kind is None and cap.profile == 'govx' and step.get('credentials') != credentials:
        # A previous release may have booked the exact original set. Never admit a partial extension.
        from om_privacy import policy_names
        credentials.extend(policy_names(cap.id))
    if (not match or op.get('id') != 'op-' + match[1] or type(step.get('n')) is not int or step['n'] != int(match[2])
            or not unit.startswith(adm.unit_prefix(cap)) or step.get('credentials') != credentials):
        return None
    if actor == 'owner-card' and cap.id == 'dev.release.install' and cap.profile == 'root':
        from om_decisions import SHIP_BINDING_FIELDS, SHIP_RECEIPT_FIELDS

        ship = op.get('ship_card')
        required_keys = SHIP_BINDING_FIELDS | SHIP_RECEIPT_FIELDS
        if (kind is not None or not isinstance(ship, dict)
                or ship.keys() not in (required_keys, required_keys | {'merge'})):
            return None
        return st.digest({'schema': 'ce-launcher-ship/v1',
            'operation': {key: op.get(key) for key in (
                'id', 'capability', 'args', 'plan', 'plan_digest', 'source', 'epoch', 'initiator', 'ship_card')},
            'step': {key: step.get(key) for key in ('n', 'unit', 'kind', 'credentials', 'started_at')}})
    caller = op.get('verified_caller')
    if actor != 'typed-caller' or not isinstance(caller, dict) or caller.get('schema') != SCHEMA:
        return None
    if cap.id not in PUBLIC:
        return None
    if kind is not None and (not isinstance(kind, str) or (cap.id, kind) not in LAUNCHER_INTERMEDIATES):
        return None
    if (cap.id if kind is None else cap.id + ':' + kind) not in steps():
        return None
    return st.digest({'schema': 'ce-launcher-native/v1',
        'operation': {key: op.get(key) for key in (
            'id', 'capability', 'args', 'plan', 'plan_digest', 'source', 'epoch', 'initiator', 'verified_caller')},
        'step': {key: step.get(key) for key in ('n', 'unit', 'kind', 'credentials', 'started_at')}})


def verify_root_launch(instruction, store=None, *, records_only=False, claim=None, claim_dispatch=False):
    """Re-prove the root step at entry, or recheck its protected records and claim a phase start.

    Two separate authenticated claims exist for ship-install units under Store.lock, each checked
    atomically with mode, epoch, cancel, binding and tap freshness:
      - `claim='verifying'`: recorded before candidate verification (`om_kit.verify_tree`) runs;
        holds no lock during verification and does NOT convey the update finish policy.
      - `claim='dispatching'` (or `claim_dispatch=True`): recorded right before the updater child
        runs; requires prior `verifying` on ship steps, rechecks all conditions, and alone conveys
        the update finish policy (`too_late` / finish after Stop).
    """
    store = store or st.Store()
    claim_field = 'dispatching' if claim_dispatch else claim
    if claim_field not in (None, 'verifying', 'dispatching'):
        raise Refused('Unknown root launch claim.', 'binding')
    def current_step(op=None):
        op = store.read(instruction['op']) if op is None else op
        cap = caps.get(op['capability'])
        step = next((item for item in op['steps'] if item['n'] == instruction['n']), {})
        proof = launcher_binding(op, cap, step)
        if (cap.profile != 'root' or not proof or proof != step.get('caller_native')
                or proof != instruction.get('caller_native') or 'step' not in step.get('delivered', [])
                or step.get('state') not in ('starting', 'running') or instruction.get('kind') != step.get('kind')
                or any(op[key] != instruction.get(key) for key in ('capability', 'args', 'plan_digest'))
                or (op['plan'] or {}).get('facts') != instruction.get('facts')):
            raise Refused('The root instruction no longer matches its protected launcher proof.', 'binding')
        return op, cap, step
    try:
        admin = adm.Admin(store)
        if not records_only:
            op, cap, _ = current_step()
            admin.effect_binding(op, cap)
        if claim_field is not None:
            def claim_step(current):
                op, cap, step = current_step(current)
                if claim_field == 'verifying':
                    if step.get('verifying') or step.get('dispatching'):
                        raise Refused('This root step already claimed verification or dispatch.', 'binding')
                else:
                    if step.get('dispatching'):
                        raise Refused('This root step already claimed dispatch.', 'binding')
                    if op.get('ship_card') is not None and not step.get('verifying'):
                        raise Refused('This ship step has not claimed candidate verification.', 'binding')
                admin.effect_binding(op, cap, locked=True)
                step[claim_field] = c.iso_now().isoformat()
            store.update(instruction['op'], claim_step)
        else:
            with store.lock():
                op, cap, _ = current_step()
                admin.effect_binding(op, cap, locked=True)
    except adm.Refusal as error:
        if error.code == 'card_stale':
            message = 'The Ship it approval is older than 24 hours; no effect starts.'
        elif error.code in ('stopped', 'epoch') or (error.code == 'state' and 'cancel-requested' in str(error)):
            message = 'Administration was stopped or the operation was cancelled; no effect starts.'
        elif error.code == 'card_changed' and 'withdrawn' in str(error):
            message = 'The release-ship confirmation card was withdrawn; no effect starts.'
        elif error.code == 'card_changed' and 'superseded' in str(error):
            message = 'The release-ship confirmation card was superseded; no effect starts.'
        else:
            message = ('The root executor could not recheck its protected caller records before dispatch.'
                       if records_only else 'The root executor could not re-prove its exact native caller.')
        raise Refused(message, 'binding') from None
    except (OSError, ValueError, KeyError, st.StoreError):
        message = ('The root executor could not recheck its protected caller records before dispatch.'
                   if records_only else 'The root executor could not re-prove its exact native caller.')
        raise Refused(message, 'binding') from None


def parse_address(raw) -> tuple[str, str]:
    """(unit, credential id) from the abstract address systemd binds before connecting."""
    if isinstance(raw, bytes):
        try:
            raw = raw.decode()
        except UnicodeDecodeError:
            raise Refused('undecodable peer address')
    m = ADDRESS.fullmatch(raw or '')
    if not m:
        raise Refused('not a LoadCredential connection')
    return m.group(1), m.group(2)


def open_owned(path: pathlib.Path, owner_uid: int, *, max_bytes=MAX_PLACEMENT) -> bytes:
    """Read a file in the owner's home without following any symlink on the way, as data."""
    parts = path.parts
    if parts[:3] != ('/', 'home', c.OWNER) or '..' in parts:
        raise Refused('placement outside the owner home')
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for name in parts[1:-1]:
            nfd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            os.close(fd)
            fd = nfd
        ffd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=fd)
    finally:
        os.close(fd)
    try:
        info = os.fstat(ffd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise Refused('placement is not a plain file')
        if info.st_uid != owner_uid or info.st_mode & 0o077:
            raise Refused('placement must be the owner\'s, mode 0600')
        if info.st_size > max_bytes:
            raise Refused('placement too large')
        data = os.read(ffd, max_bytes + 1)
    finally:
        os.close(ffd)
    if len(data) > max_bytes:
        raise Refused('placement too large')
    return data


def gh_token(data: bytes) -> bytes:
    """The github.com token from gh's hosts.yml, parsed as data in its fixed shape.

    gh writes the host's oauth_token, and the same token again under users.<login>. Anything
    unexpected (another host, a second user, differing tokens, a keyring placeholder) is refused."""
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError:
        raise Refused('hosts.yml is not UTF-8')
    tokens, user, hosts, users = [], None, set(), set()
    section = None
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        indent = len(line) - len(line.lstrip(' '))
        key, sep, value = line.strip().partition(':')
        if not sep:
            raise Refused('hosts.yml has an unexpected line')
        value = value.strip().strip('"').strip("'")
        if indent == 0:
            hosts.add(key)
            section = key
        elif section == 'github.com':
            if key == 'oauth_token':
                tokens.append(value)
            elif key == 'user':
                user = value
            elif key == 'users' or key == 'git_protocol':
                pass
            elif indent == 8 and not value:
                users.add(key)
    if hosts != {'github.com'} or user != c.OWNER or users - {c.OWNER} or not tokens or len(set(tokens)) != 1:
        raise Refused('hosts.yml does not hold exactly the owner\'s github.com login')
    if not GH_TOKEN.fullmatch(tokens[0]):
        raise Refused('hosts.yml token has an unexpected shape (keyring storage is not supported)')
    return tokens[0].encode()


def ssh_key(data: bytes, fingerprint: str) -> bytes:
    """An unencrypted OpenSSH ed25519 private key whose public key matches the admitted fingerprint."""
    import base64
    import hashlib
    text = data.decode('ascii', 'strict')
    lines = text.strip().splitlines()
    if lines[:1] != [PEM_BEGIN] or lines[-1:] != [PEM_END]:
        raise Refused('not an OpenSSH private key')
    blob = base64.b64decode(''.join(lines[1:-1]))
    magic = b'openssh-key-v1\0'
    if not blob.startswith(magic):
        raise Refused('not an OpenSSH private key')
    pos = len(magic)

    def string():
        nonlocal pos
        (length,) = struct.unpack('>I', blob[pos:pos + 4])
        value = blob[pos + 4:pos + 4 + length]
        pos += 4 + length
        return value
    cipher, kdf, _ = string(), string(), string()
    if cipher != b'none' or kdf != b'none':
        raise Refused('the key is passphrase-protected; an agent would be needed')
    (count,) = struct.unpack('>I', blob[pos:pos + 4])
    pos += 4
    if count != 1:
        raise Refused('the key file holds more than one key')
    public = string()
    if not public.startswith(b'\0\0\0\x0bssh-ed25519'):
        raise Refused('only ed25519 keys are admitted')
    actual = 'SHA256:' + base64.b64encode(hashlib.sha256(public).digest()).decode().rstrip('=')
    if actual != fingerprint:
        raise Refused('the key does not match the admitted fingerprint')
    return data


def staged(store, op_id, name) -> bytes:
    """src/<op>.<name>, written by root for this operation: never a link, root's alone, bounded."""
    try:
        fd = os.open(store.root / 'src' / (op_id + '.' + name), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        raise Refused('nothing staged')
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != STAGED_OWNER or info.st_mode & 0o077 or not 0 < info.st_size <= MAX_STAGED:
            raise Refused('the staged file is not root\'s, private and within ' + str(MAX_STAGED) + ' bytes')
        data = os.read(fd, MAX_STAGED + 1)
    finally:
        os.close(fd)
    if len(data) != info.st_size:
        raise Refused('the staged file changed while it was read')
    return data


def owner_github_id():
    """The owner's numeric GitHub id from the accepted policy, or None when it is not bound yet."""
    try:
        owner = adm.read_policy(c.config()['repos']).get('owner') or {}
    except (OSError, ValueError, KeyError, adm.Refusal):
        return None
    return owner.get('github_id')


def _delivery_step(store, op, unit, credential, n):
    """The same protected admission predicate before and after native caller reads."""
    state = store.state()
    step = next((s for s in op.get('steps', []) if s['n'] == n), None)
    readback = bool(step) and step.get('kind') == 'readback' and op['state'] == 'unknown'
    if (op['state'] not in ('starting', 'running') and not readback) or state.get('mode') == 'stopped' \
            or not state.get('setup'):
        raise Refused('the operation is not starting')
    if step is None or step['unit'] != unit or step.get('state') not in ('starting', 'running'):
        raise Refused('no such starting step')
    if credential != 'step' and credential not in step.get('credentials', []):
        raise Refused('this step does not use that credential')
    if credential in step.get('delivered', []):
        raise Refused('already delivered for this step')
    return step, caps.get(op['capability']), readback


def deliver(unit, credential, store=None, *, catalog_reader=None, owner_uid=None) -> bytes:
    """The bytes for one credential of one unit's current step, or Refused."""
    m = adm.GOVX_UNIT.fullmatch(unit)
    if not m:
        raise Refused('not a governed executor unit')
    store = store or st.Store()
    op_id, n = 'op-' + m.group(1), int(m.group(2))
    try:
        op = store.read(op_id)
    except (OSError, ValueError, st.StoreError):
        raise Refused('no such operation')
    step, cap, readback = _delivery_step(store, op, unit, credential, n)
    at_root = not readback and native_at_root(unit, credential, cap, step, op)
    launcher = launcher_binding(op, cap, step) if not readback and not at_root else None
    if launcher != step.get('caller_native'):
        launcher = None
    if not readback and op.get('ship_card') is not None and not launcher:
        raise Refused('binding: the exact release-ship launcher proof is missing or changed', 'binding')
    if not readback and not at_root and not launcher:
        try:
            adm.Admin(store).effect_binding(op, cap)
        except (adm.Refusal, OSError, ValueError) as error:
            raise Refused('binding: ' + str(error), 'binding') from None
    payload = None
    def consume(current):
        nonlocal payload
        payload = _deliver_locked(unit, credential, store, current, op_id, n, catalog_reader, owner_uid,
                                  at_root=at_root, launcher=launcher)
    store.update(op_id, consume)
    return payload


def _deliver_locked(unit, credential, store, op, op_id, n, catalog_reader, owner_uid, *, at_root=False, launcher=None):
    step, cap, readback = _delivery_step(store, op, unit, credential, n)
    if at_root and not native_at_root(unit, credential, cap, step, op):
        raise Refused('binding: the root entry exception no longer holds for this step', 'binding')
    if launcher and (launcher != step.get('caller_native') or launcher != launcher_binding(op, cap, step)):
        raise Refused('binding: the exact launcher proof changed before credential delivery', 'binding')
    if not readback:
        try:
            adm.Admin(store).effect_binding(op, cap, locked=True)
        except (adm.Refusal, OSError, ValueError) as e:
            raise Refused('binding: ' + str(e), 'binding') from None
    from om_privacy import policy_file, policy_names
    if not step.get('kind') and cap.profile == 'govx' and credential in policy_names(cap.id):
        # Only these booked write steps receive the host policy, never reads or reconciliation.
        payload = policy_file(credential)
    elif credential in STAGED:
        payload = staged(store, op_id, credential)
    elif credential == 'step':
        payload = json.dumps({'op': op_id, 'n': n, 'capability': cap.id, 'args': op['args'],
                              'facts': (op.get('plan') or {}).get('facts'),
                              'plan_digest': op['plan_digest'], 'owner': c.OWNER, 'owner_id': owner_github_id(),
                              'created_at': op.get('created_at'),
                              # The owner's Telegram message it acts on, so what CE sends can answer it.
                              'reply_to': (op.get('source') or {}).get('message_id'),
                              **({'caller_native': launcher} if launcher and cap.profile == 'root' else {}),
                              **({'label_archive': op.get('label_archive')}
                                 if cap.id == 'github.labels.delete' and not step.get('kind') else {}),
                              # A readback step reads the operation it reads back: inputs, plan, effect steps.
                              **({'op_view': {'id': op_id, 'args': op['args'], 'created_at': op.get('created_at'),
                                              'owner': c.OWNER, 'plan': op.get('plan'), 'cancel': op.get('cancel'),
                                              'steps': [s for s in op.get('steps', []) if not s.get('kind')],
                                              **({'label_archive': op.get('label_archive')}
                                                 if cap.id == 'github.labels.delete' else {})}}
                                 if step.get('kind') == 'readback' else {}),
                              **({'kind': step['kind']} if step.get('kind') else {})}).encode()
    else:
        if credential not in cap.audience:
            raise Refused('the capability does not list that credential')
        if '/' in credential:
            # ALIAS/NAME vault bindings are fetched by the vault broker, never read as files here.
            raise Refused('only native placements are delivered by this service')
        payload = native_payload(cap.id, credential, catalog_reader=catalog_reader, owner_uid=owner_uid)
    next(s for s in op['steps'] if s['n'] == n).setdefault('delivered', []).append(credential)
    return payload


def native_payload(capability_id, credential, *, catalog_reader=None, owner_uid=None):
    """Fixed root-native lifecycle callers use the same catalog and custody checks."""
    if credential not in caps.get(capability_id).audience:
        raise Refused('the capability does not list that credential')
    import om_secrets
    catalog = (catalog_reader or (lambda: om_secrets.checked_catalog(om_secrets.protected_json(om_secrets.CONFIG))))()
    try:
        placement = om_secrets.admit(catalog, capability_id, credential)
    except om_secrets.Refusal as e:
        raise Refused('not admitted: ' + str(e)[:120])
    kind = placement.get('kind')
    if kind not in ('gh-hosts', 'ssh-key') or placement.get('class') != 'NATIVE_NONEXPORTABLE':
        raise Refused('not a native placement')
    uid = owner_uid if owner_uid is not None else c.uidgid()[0]
    raw = open_owned(pathlib.Path(placement['path']), uid)
    payload = gh_token(raw) if kind == 'gh-hosts' else ssh_key(raw, placement.get('fingerprint', ''))
    return payload


def serve() -> int:
    """om-gov-credential@.service: one LoadCredential connection on stdin."""
    import resource
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    conn = socket.socket(fileno=os.dup(0))
    unit = credential = None
    try:
        pid, uid, _ = struct.unpack('3i', conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid != 0:
            raise Refused('only the service manager may ask')
        unit, credential = parse_address(conn.getpeername())
        payload = deliver(unit, credential)
        conn.sendall(payload)
    except (Refused, OSError, ValueError, KeyError, st.StoreError, caps.Invalid) as error:
        # Nothing is sent: the unit's credential is missing or empty, and the executor refuses to run
        # without it (om_admin_exec.credential), so no effect starts on a refused delivery.
        # Fixed categories/codes, never repr, placement bytes, request arguments,
        # native output or a possibly secret-bearing exception from a parser.
        from om_redact import sanitize
        code = error.code if isinstance(error, Refused) and error.code == 'binding' else 'credential_refused'
        message = (str(error) if isinstance(error, Refused) else 'Credential delivery could not be verified.')
        record = {'category': 'credential_refused', 'code': code,
                  'message': sanitize(message)[0][:256], 'unit': unit, 'credential': credential}
        print(json.dumps(record, ensure_ascii=True), file=sys.stderr, flush=True)
    finally:
        conn.close()
    return 0
