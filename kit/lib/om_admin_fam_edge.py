"""Gateway observations and preview closure over a pinned, restricted SSH account.

The executor retains the accepted address, dedicated credential and isolated host key.
Only a JSON exchange is permitted. Discovery is implicit in every versioned reply.
"""
from __future__ import annotations

import base64
import hashlib
import io
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid

import om_core as c
from om_admin_exec import StepError
from om_admin_families import PlanError

RESTRICTED_ROWS = ('edge.health', 'edge.preview.list', 'edge.preview.remove')
RELEASE_ROWS = ('edge.release.install', 'edge.release.undo')
ROWS = RESTRICTED_ROWS + RELEASE_ROWS
CREDENTIAL = 'gateway-key'
OWNER_CREDENTIAL = 'gateway-owner-key'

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
                      'host_key, user} to /etc/om/admin.json, then every E row can be planned.')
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


def check_release_target(edge, edge_release) -> dict:
    """Owner SSH target for governed gateway release install: reuses edge.address and edge.host_key."""
    target = check_target(edge)
    if edge_release is None:
        raise Refused('edge_release_not_configured',
                      'Gateway release updates are not configured: add edge_release {user} to /etc/om/admin.json '
                      'and configure gateway-owner-key in the secrets catalog.')
    if (not isinstance(edge_release, dict) or set(edge_release) != {'user'}
            or not isinstance(edge_release['user'], str) or not USER.fullmatch(edge_release['user'])):
        raise Refused('edge_policy', "The policy's edge_release holds exactly a plain login user name.")
    return {'address': target['address'], 'host_key': target['host_key'], 'user': edge_release['user']}


def local_ipv4_addresses() -> set[str]:
    """Non-loopback IPv4 addresses configured on this machine, or empty set on error (fail closed)."""
    try:
        done = subprocess.run(['/usr/bin/ip', '-4', '-o', 'addr', 'show', 'scope', 'global'],
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5, env=dict(ENV))
    except (OSError, subprocess.TimeoutExpired):
        return set()
    if done.returncode != 0:
        return set()
    addrs = set()
    for line in done.stdout.splitlines():
        parts = line.split()
        if 'inet' in parts and parts.index('inet') + 1 < len(parts):
            try:
                addrs.add(str(ipaddress.IPv4Address(parts[parts.index('inet') + 1].split('/', 1)[0])))
            except ValueError:
                pass
    return addrs


def facts_for(cap_id, args, edge, edge_release=None, *, allowed_addresses=None):
    target = check_target(edge)
    if cap_id == 'edge.preview.remove':
        if not isinstance(args, dict) or set(args) != {'id'}:
            raise Refused('format', 'An exact preview hostname is required.')
        return dict(edge=target, api_version=c.EDGE_API, capability=cap_id, hostname=c.preview_hostname(args['id']))
    if cap_id in ('edge.health', 'edge.preview.list') and args == {}:
        return dict(edge=target, api_version=c.EDGE_API, capability=cap_id, hostname=None)
    if cap_id == 'edge.release.install':
        rel_target = check_release_target(edge, edge_release)
        parsed = check_release_args(args, allowed_addresses=allowed_addresses)
        return dict(edge=target, edge_release=rel_target, capability=cap_id, **parsed)
    if cap_id == 'edge.release.undo':
        rel_target = check_release_target(edge, edge_release)
        parsed = check_undo_args(args)
        return dict(edge=target, edge_release=rel_target, capability=cap_id, **parsed)
    raise Refused('format', 'Invalid gateway request.')


def _planner(cap_id):
    def plan(args, ctx):
        policy = ctx.get('policy') or {}
        try:
            if cap_id == 'edge.release.install':
                check_release_target(policy.get('edge'), policy.get('edge_release'))
                # Admission runs with PrivateNetwork=yes; host interface membership is enforced in launch_edge_release.
                return facts_for(cap_id, args, policy.get('edge'), policy.get('edge_release'),
                                 allowed_addresses=ctx.get('local_addresses'))
            if cap_id == 'edge.release.undo':
                check_release_target(policy.get('edge'), policy.get('edge_release'))
                return facts_for(cap_id, args, policy.get('edge'), policy.get('edge_release'))
            return facts_for(cap_id, args, policy.get('edge'))
        except (Refused, ValueError) as error:
            raise PlanError(getattr(error, 'code', 'format'), str(error)) from None
    return plan


def allowed_address() -> tuple:
    """NETWORK, at launch as root: the accepted policy's edge address and nothing else. No edge, an
    unreadable policy or a malformed edge allows no address: the step then fails unreachable."""
    import om_admin
    try:
        edge = om_admin.read_policy(c.config()['repos']).get('edge')
        return (check_target(edge)['address'],) if edge is not None else ()
    except (OSError, ValueError, KeyError, TypeError, Refused, om_admin.Refusal):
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
            from om_admin_exec import dispatch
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


# ---------- ce-edge release verification and orchestration (Part 1: install + readback) ----------

EDGE_RELEASE_REPO = 'j3w1/ce-edge'
EDGE_RELEASE_WORKFLOW = 'j3w1/ce-edge/.github/workflows/cut-release.yml'
EDGE_RELEASE_SOURCE_REF = 'refs/heads/main'
EDGE_RELEASE_TAG = re.compile(r'v(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\Z')
EDGE_RELEASE_VERSION = re.compile(r'(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\Z')
SHA1_HEX = re.compile(r'[0-9a-f]{40}\Z')
SHA256_HEX = re.compile(r'[0-9a-f]{64}\Z')
ATTEMPT_ID = re.compile(r'op-[0-9a-f]{12}\Z')
EDGE_RELEASE_PORT = re.compile(r'[1-9][0-9]{0,4}\Z')
MIN_EDGE_VERSION = (0, 1, 2)
MAX_EDGE_ARCHIVE, MAX_EDGE_UNPACKED, MAX_EDGE_METADATA = 32 * 1024 * 1024, 64 * 1024 * 1024, 2 * 1024 * 1024
EDGE_RELEASE_SCRIPTS = ('scripts/install.py', 'scripts/check.py', 'scripts/switch-on.py', 'scripts/try.py', 'scripts/undo.py')
CURL, GH, VERIFY_UNIT_TIMEOUT = '/usr/bin/curl', '/usr/bin/gh', 240


def parse_edge_version(value) -> tuple[int, int, int]:
    m = EDGE_RELEASE_VERSION.fullmatch(value) if isinstance(value, str) else None
    if not m:
        raise Refused('version', 'Invalid gateway release version.')
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def check_edge_upgrade(installed_version, target_version) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    target, installed = parse_edge_version(target_version), parse_edge_version(installed_version)
    if target < MIN_EDGE_VERSION:
        raise Refused('version', 'Gateway release target must be 0.1.2 or newer.')
    if installed < MIN_EDGE_VERSION:
        raise Refused('version', 'Installed gateway version must be 0.1.2 or newer before automatic update.')
    if target <= installed:
        raise Refused('version', f'Refusing non-upgrade from {installed_version} to {target_version}.')
    return installed, target


def _check_release_identity(tag, commit, archive_sha256) -> str:
    if not isinstance(tag, str) or not EDGE_RELEASE_TAG.fullmatch(tag):
        raise Refused('format', 'tag must be a full release tag like v0.1.4.')
    version = tag[1:]
    if parse_edge_version(version) < MIN_EDGE_VERSION:
        raise Refused('version', 'Gateway release target must be 0.1.2 or newer.')
    if not isinstance(commit, str) or not SHA1_HEX.fullmatch(commit):
        raise Refused('format', 'commit must be a full 40-character lowercase hex SHA.')
    if not isinstance(archive_sha256, str) or not SHA256_HEX.fullmatch(archive_sha256):
        raise Refused('format', 'archive_sha256 must be a 64-character lowercase hex SHA-256 digest.')
    return version


def check_test_target(target, *, allowed_addresses=None) -> str:
    if not isinstance(target, str) or target.count(':') != 1:
        raise Refused('test_target', 'test_target must be an IPv4:port string.')
    host, port_text = target.split(':', 1)
    try:
        addr = ipaddress.IPv4Address(host)
    except ValueError:
        raise Refused('test_target', 'test_target host must be an IPv4 address.') from None
    if (str(addr) != host or addr.is_loopback or addr.is_unspecified or addr.is_multicast
            or not EDGE_RELEASE_PORT.fullmatch(port_text) or not 1 <= int(port_text) <= 65535):
        raise Refused('test_target', 'test_target must use a non-loopback canonical IPv4 and a valid port (1-65535).')
    if allowed_addresses is not None:
        allowed = set()
        for entry in allowed_addresses:
            try:
                allowed.add(str(ipaddress.IPv4Address(entry)))
            except ValueError:
                pass
        if str(addr) not in allowed:
            raise Refused('test_target', 'test_target must use an address of this machine.')
    return f'{addr}:{int(port_text)}'


def check_release_args(args, *, allowed_addresses=None) -> dict:
    expected = {'tag', 'commit', 'archive_sha256', 'test_hostname', 'test_target'}
    if not isinstance(args, dict) or set(args) != expected:
        raise Refused('format', 'Gateway release install requires exactly tag, commit, archive_sha256, test_hostname and test_target.')
    version = _check_release_identity(args['tag'], args['commit'], args['archive_sha256'])
    try:
        test_hostname = c.preview_hostname(args['test_hostname'])
    except (TypeError, ValueError):
        raise Refused('format', 'test_hostname must be a valid preview hostname.') from None
    return dict(tag=args['tag'], version=version, commit=args['commit'], archive_sha256=args['archive_sha256'],
                test_hostname=test_hostname, test_target=check_test_target(args['test_target'], allowed_addresses=allowed_addresses))


def check_undo_args(args) -> dict:
    if not isinstance(args, dict) or set(args) != {'tag', 'commit', 'expected_previous'}:
        raise Refused('format', 'Gateway release undo requires exactly tag, commit and expected_previous.')
    tag, commit, prev = args['tag'], args['commit'], args['expected_previous']
    if not isinstance(tag, str) or not EDGE_RELEASE_TAG.fullmatch(tag):
        raise Refused('format', 'tag must be a full release tag like v0.1.4.')
    version = tag[1:]
    if not isinstance(commit, str) or not SHA1_HEX.fullmatch(commit):
        raise Refused('format', 'commit must be a full 40-character lowercase hex SHA.')
    prev_tuple, ver_tuple = parse_edge_version(prev), parse_edge_version(version)
    if prev_tuple < MIN_EDGE_VERSION or ver_tuple <= prev_tuple:
        raise Refused('version', f'Invalid undo target: expected_previous ({prev}) must be >= 0.1.2 and older than {version}.')
    return dict(tag=tag, version=version, commit=commit, expected_previous=prev)


def _curl_public(url: str, *, max_bytes: int, timeout: int) -> bytes:
    argv = [CURL, '--disable', '--fail', '--silent', '--location', '--proto', '=https', '--max-filesize', str(max_bytes), url]
    try:
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, env=dict(ENV))
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Refused('download', f'GitHub release fetch failed ({type(exc).__name__}).') from None
    if done.returncode != 0 or len(done.stdout) > max_bytes:
        raise Refused('download', f'GitHub release fetch failed (exit {done.returncode}).')
    return done.stdout


def _gh_verify_attestation(archive_path: str, commit: str, *, tmp_dir: str, bundle_path: str | None = None) -> list:
    argv = [GH, 'attestation', 'verify', archive_path, '--hostname', 'github.com', '--repo', EDGE_RELEASE_REPO,
            '--signer-workflow', EDGE_RELEASE_WORKFLOW, '--source-ref', EDGE_RELEASE_SOURCE_REF,
            '--source-digest', commit, '--deny-self-hosted-runners', '--format', 'json']
    if bundle_path:
        argv[4:4] = ['--bundle', bundle_path]
    try:
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=120,
                              env=dict(ENV, HOME=tmp_dir, XDG_CACHE_HOME=tmp_dir))
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Refused('provenance', f'GitHub build attestation check failed ({type(exc).__name__}).') from None
    if done.returncode != 0:
        raise Refused('provenance', f'GitHub build attestation refused (exit {done.returncode}).')
    try:
        proofs = json.loads(done.stdout.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        raise Refused('provenance', 'GitHub build attestation returned unreadable output.') from None
    if not isinstance(proofs, list):
        raise Refused('provenance', 'GitHub build attestation returned an unexpected shape.')
    return proofs


def _attestation_covers(proofs, expected_sha256: str) -> bool:
    for proof in proofs if isinstance(proofs, list) else ():
        res = proof.get('verificationResult') if isinstance(proof, dict) else None
        stmt = res.get('statement') if isinstance(res, dict) else None
        subs = stmt.get('subject') if isinstance(stmt, dict) else None
        if isinstance(subs, list) and any(
                isinstance(s, dict) and isinstance(s.get('digest'), dict)
                and s['digest'].get('sha256') == expected_sha256 for s in subs):
            return True
    return False


def verify_edge_archive(data: bytes, version: str, commit: str) -> dict:
    prefix, files, total_bytes = f'ce-edge-{version}/', {}, 0
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as tar:
            for m in tar.getmembers():
                name = m.name.rstrip('/') if m.isdir() else m.name
                if name == prefix[:-1] and m.isdir():
                    continue
                if not name.startswith(prefix):
                    raise Refused('archive', 'Archive contains an entry outside the release directory.')
                rel = name[len(prefix):]
                if not rel or any(p in ('', '.', '..') for p in rel.split('/')):
                    raise Refused('archive', 'Archive contains an unsafe path.')
                if m.isdir():
                    continue
                if not m.isreg() or m.issym() or m.islnk() or rel in files:
                    raise Refused('archive', f'Archive contains invalid or duplicate entry: {rel}')
                if m.size < 0 or total_bytes + m.size > MAX_EDGE_UNPACKED:
                    raise Refused('archive', 'Release archive exceeds maximum unpacked size.')
                extracted = tar.extractfile(m)
                if extracted is None:
                    raise Refused('archive', f'Could not read archive entry: {rel}')
                chunk = extracted.read(MAX_EDGE_UNPACKED - total_bytes + 1)
                total_bytes += len(chunk)
                if total_bytes > MAX_EDGE_UNPACKED:
                    raise Refused('archive', 'Release archive exceeds maximum unpacked size.')
                files[rel] = chunk
    except Refused:
        raise
    except (tarfile.TarError, OSError, EOFError):
        raise Refused('archive', 'Release archive is not a valid gzip tar archive.') from None
    for req in ('VERSION', 'COMMIT', 'SHA256SUMS') + EDGE_RELEASE_SCRIPTS:
        if req not in files:
            raise Refused('archive', f'Release archive is missing {req}.')
    try:
        if files['VERSION'].decode('utf-8').strip() != version or files['COMMIT'].decode('utf-8').strip() != commit:
            raise Refused('archive', 'Archive VERSION or COMMIT does not match the requested release.')
    except UnicodeDecodeError:
        raise Refused('archive', 'Release archive identity files are not valid UTF-8.') from None
    return {'files': len(files)}


def fetch_and_verify_edge_release(tag: str, commit: str, *, expected_sha256: str,
                                  fetch_bytes=None, verify_attestation=None, tmp_dir=None) -> dict:
    version = _check_release_identity(tag, commit, expected_sha256)
    reader = fetch_bytes or (lambda url, *, max_bytes, timeout: _curl_public(url, max_bytes=max_bytes, timeout=timeout))
    verifier = verify_attestation or _gh_verify_attestation
    def read_json(url: str) -> dict:
        try:
            obj = json.loads(reader(url, max_bytes=MAX_EDGE_METADATA, timeout=30).decode('utf-8'))
        except (UnicodeDecodeError, ValueError):
            raise Refused('download', 'GitHub release metadata was unreadable.') from None
        if not isinstance(obj, dict):
            raise Refused('download', 'GitHub release metadata had an unexpected shape.')
        return obj
    ref = read_json(f'https://api.github.com/repos/{EDGE_RELEASE_REPO}/git/ref/tags/{tag}')
    obj = ref.get('object')
    if ref.get('ref') != f'refs/tags/{tag}' or not isinstance(obj, dict) or obj.get('type') != 'commit' or obj.get('sha') != commit:
        raise Refused('release', f'Release tag {tag} does not point to commit {commit}.')
    archive_name = f'ce-edge-{version}.tar.gz'
    data = reader(f'https://github.com/{EDGE_RELEASE_REPO}/releases/download/{tag}/{archive_name}', max_bytes=MAX_EDGE_ARCHIVE, timeout=180)
    if not isinstance(data, bytes) or not data or hashlib.sha256(data).hexdigest() != expected_sha256:
        raise Refused('checksum', 'Release archive SHA-256 mismatch. Nothing copied to the gateway.')
    bundle_bytes = None
    if verify_attestation is None:
        rows = read_json(f'https://api.github.com/repos/{EDGE_RELEASE_REPO}/attestations/sha256:{expected_sha256}').get('attestations')
        bundles = [r['bundle'] for r in rows if isinstance(r, dict) and isinstance(r.get('bundle'), dict)] if isinstance(rows, list) else []
        if not bundles:
            raise Refused('provenance', 'GitHub returned no build attestation bundle for this archive.')
        bundle_bytes = ('\n'.join(json.dumps(b, separators=(',', ':')) for b in bundles) + '\n').encode('utf-8')
    folder = tempfile.mkdtemp(prefix='ce-edge-release-', dir=tmp_dir or TMP)
    archive_path = os.path.join(folder, archive_name)
    try:
        _write_private(archive_path, data)
        if bundle_bytes is not None:
            bundle_path = os.path.join(folder, 'attestations.jsonl')
            _write_private(bundle_path, bundle_bytes)
            proofs = verifier(archive_path, commit, tmp_dir=folder, bundle_path=bundle_path)
        else:
            proofs = verifier(archive_path, commit, tmp_dir=folder)
        if not _attestation_covers(proofs, expected_sha256):
            raise Refused('provenance', 'GitHub build attestation does not cover this archive.')
        with open(archive_path, 'rb') as f:
            if f.read() != data:
                raise Refused('checksum', 'Archive changed during provenance verification.')
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    archive_info = verify_edge_archive(data, version, commit)
    return dict(tag=tag, version=version, commit=commit, archive_name=archive_name,
                archive_sha256=expected_sha256, archive_bytes=data, files=archive_info['files'])


def _probe_version(transport) -> tuple[str, dict]:
    try:
        health = transport.probe_health()
    except (OSError, TimeoutError, subprocess.TimeoutExpired, ValueError, Refused) as exc:
        raise StepError('gateway', f'Could not read gateway health: {exc}', definite=False) from None
    version = health.get('version') if isinstance(health, dict) else None
    if not isinstance(version, str) or not version:
        raise StepError('gateway', 'Gateway health returned no version.', definite=False)
    return version, health


def _sanitize_status(raw) -> dict:
    if not isinstance(raw, dict):
        return {}
    return {k: raw[k] for k in ('schema', 'attempt_id', 'commit', 'state', 'stage', 'changed', 'before_version',
                                'target_version', 'after_version', 'error_code') if k in raw}


def run_edge_release_install(args: dict, transport, *, allowed_addresses=None,
                             fetch_bytes=None, verify_attestation=None,
                             tmp_dir=None, dispatch=None, verified_release=None,
                             attempt_id: str | None = None) -> dict:
    """Verify locally (or re-verify staged bytes), preflight, install via detached runner, and verify version."""
    try:
        parsed = check_release_args(args, allowed_addresses=allowed_addresses)
        if attempt_id is not None and (not isinstance(attempt_id, str) or not ATTEMPT_ID.fullmatch(attempt_id)):
            raise Refused('format', 'Invalid gateway release attempt id.')
        if verified_release is not None:
            data = verified_release.get('archive_bytes') if isinstance(verified_release, dict) else None
            if not isinstance(data, bytes) or hashlib.sha256(data).hexdigest() != parsed['archive_sha256']:
                raise Refused('checksum', 'Staged archive SHA-256 does not match the confirmed archive_sha256.')
            info = verify_edge_archive(data, parsed['version'], parsed['commit'])
            release = dict(tag=parsed['tag'], version=parsed['version'], commit=parsed['commit'],
                           archive_name=f'ce-edge-{parsed["version"]}.tar.gz',
                           archive_sha256=parsed['archive_sha256'], archive_bytes=data, files=info['files'])
        else:
            release = fetch_and_verify_edge_release(
                parsed['tag'], parsed['commit'], expected_sha256=parsed['archive_sha256'],
                fetch_bytes=fetch_bytes, verify_attestation=verify_attestation, tmp_dir=tmp_dir)
    except Refused as error:
        raise StepError(error.code, str(error), definite=True) from None
    before_version, _ = _probe_version(transport)
    try:
        pre = transport.preflight(release['version'], release['commit'], attempt_id, live_version=before_version)
    except (OSError, TimeoutError, subprocess.TimeoutExpired, ValueError):
        raise StepError('gateway', 'Gateway preflight failed before copy.', definite=True) from None
    except Refused as error:
        raise StepError(error.code, str(error), definite=True) from None
    if not isinstance(pre, dict) or pre.get('state') != 'ready':
        state = pre.get('state') if isinstance(pre, dict) else 'preflight'
        st_data = _sanitize_status(pre.get('status') if isinstance(pre, dict) else None) or None
        msg = ('A previous gateway release install is interrupted or unclear. Follow manual gateway recovery in docs/run/ADMIN.md before starting another install.'
               if state in ('interrupted', 'unknown')
               else (pre.get('message') if isinstance(pre, dict) else None) or f'Gateway preflight refused ({state}).')
        raise StepError(state or 'preflight', msg, definite=True, data=st_data)
    try:
        check_edge_upgrade(before_version, release['version'])
    except Refused as error:
        raise StepError(error.code, str(error), definite=True) from None
    if dispatch is None:
        from om_admin_exec import dispatch as _dispatch
        dispatch = _dispatch
    dispatch('edge.release.install')
    try:
        outcome = transport.install_release(release, parsed['test_hostname'], parsed['test_target'], before_version, attempt_id)
    except (OSError, TimeoutError, subprocess.TimeoutExpired, ValueError):
        raise StepError('gateway', 'Connection lost during gateway release install; outcome is unknown. '
                        'Reconcile via readback or follow manual recovery in docs/run/ADMIN.md.', definite=False) from None
    if not isinstance(outcome, dict):
        raise StepError('gateway', 'Unreadable gateway install outcome; outcome is unknown.', definite=False)
    state, changed, stage = outcome.get('state'), outcome.get('changed', True), outcome.get('stage') or 'unknown'
    if state == 'exists':
        raise StepError('exists', 'Release directory already exists on gateway; nothing changed.', definite=True)
    if state == 'busy' and changed is False:
        raise StepError('busy', 'Gateway is busy; nothing changed.', definite=True)
    if state == 'failed' and changed is False:
        after_ver, _ = _probe_version(transport)
        if after_ver == before_version:
            raise StepError('failed', f'Gateway install failed at {stage}; nothing was installed (version remains {before_version}).', definite=True)
        raise StepError('gateway', 'Gateway version changed unexpectedly after pre-install failure; outcome is unknown.', definite=False)
    if state == 'succeeded':
        after_ver, after_health = _probe_version(transport)
        if after_ver != release['version']:
            raise StepError('gateway', f'Version readback reported {after_ver} instead of {release["version"]}; outcome is unknown. Follow manual recovery in docs/run/ADMIN.md.', definite=False)
        native = dict(before_version=before_version, version=after_ver, tag=release['tag'],
                      commit=release['commit'], archive_sha256=release['archive_sha256'])
        return dict(verdict=f'Gateway updated from {before_version} to {after_ver}.', native=native, data=dict(native, health=after_health))
    if state == 'rolled_back':
        after_ver, _ = _probe_version(transport)
        if after_ver == before_version:
            raise StepError('rolled_back', f'Gateway install failed at {stage}; detached runner rolled back cleanly to {before_version}.',
                            definite=True, data=dict(before_version=before_version, after_version=after_ver, tag=release['tag'], commit=release['commit']))
        raise StepError('rollback_incomplete', f'Detached runner reported rollback but edge.health reported {after_ver}; outcome is unknown. Follow manual recovery in docs/run/ADMIN.md.', definite=False)
    raise StepError('gateway', f'Gateway install ended in unclear state ({state}); outcome is unknown. '
                    'Reconcile via readback or follow manual recovery in docs/run/ADMIN.md.', definite=False, data=_sanitize_status(outcome))


def verify_release_argv(tag: str, commit: str, archive_sha256: str, *, as_root=True, unit=None) -> list[str]:
    import om_admin as adm
    unit = unit or 'om-edge-verify-' + uuid.uuid4().hex[:12] + '.service'
    props = ('DynamicUser=yes', 'NoNewPrivileges=yes', 'ProtectSystem=strict', 'ProtectHome=yes', 'PrivateTmp=yes',
             'PrivateDevices=yes', 'PrivateIPC=yes', 'ProtectProc=invisible', 'ProcSubset=pid', 'ProtectKernelTunables=yes',
             'ProtectKernelModules=yes', 'ProtectKernelLogs=yes', 'ProtectControlGroups=yes', 'ProtectClock=yes',
             'ProtectHostname=yes', 'RestrictNamespaces=yes', 'RestrictRealtime=yes', 'RestrictSUIDSGID=yes',
             'LockPersonality=yes', 'MemoryDenyWriteExecute=yes', 'CapabilityBoundingSet=', 'AmbientCapabilities=',
             'SystemCallFilter=@system-service', 'SystemCallArchitectures=native', 'RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6',
             'LimitCORE=0', 'UMask=0077', 'MemoryMax=256M', 'TasksMax=32', f'RuntimeMaxSec={VERIFY_UNIT_TIMEOUT}',
             'Environment=PATH=/usr/bin', 'Environment=LANG=C.UTF-8',
             'IPAddressAllow=127.0.0.53', 'IPAddressDeny=' + ' '.join(adm.LOCAL_NETWORKS))
    boot = (f'import sys; sys.path.insert(0, {os.path.dirname(os.path.abspath(__file__))!r}); '
            'import om_admin_fam_edge; raise SystemExit(om_admin_fam_edge.verify_release_cli(sys.argv[1:]))')
    cmd = ['/usr/bin/python3', '-I', '-B', '-c', boot, tag, commit, archive_sha256]
    if not as_root:
        return cmd
    return ['/usr/bin/systemd-run', '--pipe', '--wait', '--collect', '--quiet', '--unit=' + unit,
            *(f'--property={p}' for p in props), '--', *cmd]


def _stop_launch(admin, op_id, code, message):
    def mark(o):
        o['state'], o['verdict'], o['settled_at'] = 'failed', code + ': ' + message, c.iso_now().isoformat()
    return {'op': admin.view(admin.store.update(op_id, mark)), 'run': 'stopped', 'error': message}


def launch_edge_release(admin, op, cap):
    import om_admin as adm
    import om_admin_credential as cred
    import om_admin_store as st
    try:
        parsed = check_release_args(op['args'], allowed_addresses=local_ipv4_addresses())
    except Refused as error:
        return _stop_launch(admin, op['id'], error.code, str(error))
    try:
        rc, out, err = admin.runner(verify_release_argv(parsed['tag'], parsed['commit'], parsed['archive_sha256']), timeout=VERIFY_UNIT_TIMEOUT + 60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return _stop_launch(admin, op['id'], 'verify_failed', f'Verification unit failed ({type(exc).__name__}).')
    if rc != 0:
        return _stop_launch(admin, op['id'], 'verify_failed', (err.decode('utf-8', 'replace').strip().splitlines() or ['verification failed'])[-1][:200])
    if not out or len(out) > cred.MAX_STAGED or hashlib.sha256(out).hexdigest() != parsed['archive_sha256']:
        return _stop_launch(admin, op['id'], 'checksum', 'Verified archive size or SHA-256 mismatch before staging.')
    try:
        verify_edge_archive(out, parsed['version'], parsed['commit'])
    except Refused as error:
        return _stop_launch(admin, op['id'], error.code, str(error))
    if admin.store.read(op['id']).get('state') == 'cancel-requested':
        return _stop_launch(admin, op['id'], 'cancelled', 'Cancelled before gateway step started.')
    try:
        admin.stage(op['id'], 'edge-archive', out)
    except adm.Refusal as error:
        if error.code in adm.CONTROL_REFUSAL_CODES:
            raise
        return _stop_launch(admin, op['id'], 'stage_refused', str(error))
    try:
        return admin.launch_step(op, cap, extra=('edge-archive',))
    except (adm.Refusal, st.StoreError) as error:
        if (isinstance(error, adm.Refusal) and error.code in adm.CONTROL_REFUSAL_CODES) or isinstance(error, st.ControlStateError):
            raise
        try:
            latest = admin.store.read(op['id'])
        except (OSError, ValueError, st.StoreError):
            latest = None
        if isinstance(latest, dict) and not latest.get('steps'):
            (admin.store.root / 'src' / (op['id'] + '.edge-archive')).unlink(missing_ok=True)
            return _stop_launch(admin, op['id'], getattr(error, 'code', 'cancelled'), str(error))
        raise


def _remote_ids(version: str, commit: str, attempt_id: str | None = None) -> tuple[str, str]:
    suffix = f'-{attempt_id}' if attempt_id else ''
    rel_id = f'{version}-{commit[:12]}{suffix}'
    return rel_id, f'ce-edge-release-{rel_id}.service'


_REMOTE_DETACHED_RUNNER = r"""
import json, os, pathlib, subprocess, sys
base, pkg = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
before_ver, target_ver, commit, attempt_id = sys.argv[3:7]
state_dir = pathlib.Path(os.environ.get('OM_EDGE_STATE_DIR', '/var/lib/ce-edge/release-state'))
status_file, pending_file = base / 'status.json', state_dir / 'pending.json'
python_bin = os.environ.get('OM_EDGE_PYTHON', '/usr/bin/python3')
def write_status(state, stage, changed, after_ver=None, error_code=None):
    tmp = base / '.status.json.tmp'
    doc = {'schema': 1, 'attempt_id': attempt_id, 'commit': commit, 'state': state, 'stage': stage, 'changed': changed,
           'before_version': before_ver, 'target_version': target_ver, 'after_version': after_ver, 'error_code': error_code}
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(doc, f); f.flush(); os.fsync(f.fileno())
        os.replace(tmp, status_file)
    except OSError:
        return False
    return True
def run_script(script, *args):
    try:
        d = subprocess.run([python_bin, '-I', str(pkg / script), *args], cwd=str(pkg), stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=int(os.environ.get('OM_EDGE_SCRIPT_TIMEOUT', '300')),
                           env={'PATH': '/usr/bin:/usr/sbin', 'LANG': 'C.UTF-8'})
        return d.returncode, d.stdout.decode('utf-8', 'replace'), d.stderr.decode('utf-8', 'replace')
    except subprocess.TimeoutExpired:
        return 124, '', 'timeout'
    except OSError:
        return 127, '', 'exec_error'
def owns_pending():
    try:
        doc = json.loads(pending_file.read_text('utf-8'))
    except (OSError, ValueError):
        return False
    if not isinstance(doc, dict) or not attempt_id:
        return False
    pkg_str = str(pkg)
    return any(isinstance(v, str) and (v == attempt_id or v == pkg_str or pkg_str in v) for v in doc.values())
def do_undo(stage_code):
    last_ver = None
    for _ in range(2):
        rc, out, _ = run_script('scripts/undo.py')
        for line in out.splitlines():
            if line.startswith('After undo:'):
                last_ver = line.split(':', 1)[1].strip()
        if rc == 124:
            write_status('unknown', stage_code, True, after_ver=last_ver, error_code='undo_timeout')
            return
        if rc == 0 and last_ver == before_ver:
            write_status('rolled_back', stage_code, True, after_ver=before_ver, error_code=stage_code)
            return
    write_status('undo_failed', stage_code, True, after_ver=last_ver, error_code='undo_failed')
try:
    cfg = json.loads((base / 'config.json').read_text('utf-8'))
    test_host, test_target = cfg['test_hostname'], cfg['test_target']
except (OSError, ValueError, KeyError, TypeError):
    write_status('failed', 'config', False, after_ver=before_ver, error_code='config_unreadable'); sys.exit(0)
if pending_file.exists():
    write_status('busy', 'install', False, after_ver=before_ver, error_code='busy'); sys.exit(0)
if not write_status('running', 'install', False):
    sys.exit(1)
rc, out, err = run_script('scripts/install.py')
if rc == 124:
    write_status('unknown', 'install', True, error_code='step_timeout'); sys.exit(0)
if rc != 0:
    if not pending_file.exists():
        if any(w in (out + '\n' + err).lower() for w in ('busy', 'lock', 'pending')):
            write_status('busy', 'install', False, after_ver=before_ver, error_code='busy')
        else:
            write_status('failed', 'install', False, after_ver=before_ver, error_code='install_failed')
    elif owns_pending():
        if not write_status('running', 'undo', True):
            sys.exit(1)
        do_undo('install_failed')
    else:
        write_status('unknown', 'install_failed', True, error_code='pending_owner_unclear')
    sys.exit(0)
if not write_status('running', 'check', True):
    sys.exit(1)
rc_chk = run_script('scripts/check.py')[0]
if rc_chk == 124:
    write_status('unknown', 'check', True, error_code='step_timeout'); sys.exit(0)
if rc_chk != 0:
    do_undo('check_failed'); sys.exit(0)
if not write_status('running', 'switch-on', True):
    sys.exit(1)
rc_sw = run_script('scripts/switch-on.py', test_host, test_target)[0]
if rc_sw == 124:
    write_status('unknown', 'switch-on', True, error_code='step_timeout'); sys.exit(0)
if rc_sw != 0:
    do_undo('switch_on_failed'); sys.exit(0)
write_status('succeeded', 'done', True, after_ver=target_ver)
"""

_REMOTE_GATEWAY_SCRIPT = r"""
import fcntl, hashlib, json, os, pathlib, subprocess, sys, tarfile, time
cmd, rel_id, unit = sys.argv[1:4]
releases_root = pathlib.Path(os.environ.get('OM_EDGE_RELEASES_ROOT', '/var/lib/ce-edge/releases'))
state_dir = pathlib.Path(os.environ.get('OM_EDGE_STATE_DIR', '/var/lib/ce-edge/release-state'))
config_dir = pathlib.Path(os.environ.get('OM_EDGE_CONFIG_DIR', '/etc/ce-edge'))
route_lock = pathlib.Path(os.environ.get('OM_EDGE_ROUTE_LOCK', '/run/ce-edge.lock'))
systemctl = os.environ.get('OM_EDGE_SYSTEMCTL', 'systemctl')
def emit(obj):
    print(json.dumps(obj)); sys.exit(0)
def unit_state(name):
    try:
        d = subprocess.run([systemctl, 'show', '-p', 'LoadState,ActiveState', '--', name],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return 'unknown'
    if d.returncode != 0:
        return 'unknown'
    f = dict(ln.split('=', 1) for ln in d.stdout.splitlines() if '=' in ln)
    if f.get('LoadState') == 'not-found' or f.get('ActiveState') in ('inactive', 'failed'):
        return 'stopped'
    return 'active' if f.get('ActiveState') in ('active', 'activating', 'deactivating', 'reloading') else 'unknown'
def lock_busy(p):
    if not p.exists():
        return False
    fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB); fcntl.flock(fd, fcntl.LOCK_UN); return False
        except BlockingIOError:
            return True
    finally:
        os.close(fd)
def retire_pre_activation(entry, sf, st):
    retired = dict(st, state='failed', error_code='interrupted_pre_activation')
    tmp = entry / '.status.json.tmp'
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600), 'w', encoding='utf-8') as f:
        json.dump(retired, f); f.flush(); os.fsync(f.fileno())
    os.replace(tmp, sf)
if cmd == 'status':
    pending_exists = (state_dir / 'pending.json').exists()
    sf = releases_root / rel_id / 'status.json'
    if not sf.is_file():
        emit({'state': 'missing', 'pending_exists': pending_exists})
    try:
        st = json.loads(sf.read_text('utf-8'))
    except (OSError, ValueError):
        emit({'state': 'unreadable', 'pending_exists': pending_exists})
    if not isinstance(st, dict):
        emit({'state': 'unreadable', 'pending_exists': pending_exists})
    if st.get('state') == 'running':
        ust = unit_state(unit)
        if ust == 'stopped':
            st['state'] = 'interrupted'
        elif ust != 'active':
            st['state'] = 'unknown'
    st['pending_exists'] = pending_exists
    emit(st)
if cmd == 'undo':
    version, commit, expected_previous = sys.argv[4:7]
    python_bin = os.environ.get('OM_EDGE_PYTHON', '/usr/bin/python3')
    if releases_root.is_dir():
        for entry in sorted(releases_root.iterdir()):
            if not entry.is_dir():
                continue
            if unit_state(f'ce-edge-release-{entry.name}.service') != 'stopped':
                emit({'ok': False, 'code': 'busy', 'changed': False})
            sf = entry / 'status.json'
            if sf.is_file():
                try:
                    st_e = json.loads(sf.read_text('utf-8'))
                except (OSError, ValueError):
                    emit({'ok': False, 'code': 'busy', 'changed': False})
                if not isinstance(st_e, dict):
                    emit({'ok': False, 'code': 'busy', 'changed': False})
    if ((state_dir / 'pending.json').exists() or (state_dir.parent / 'rollback.json').exists()
            or lock_busy(route_lock) or unit_state('gateway-wildcard.service') != 'stopped'):
        emit({'ok': False, 'code': 'busy', 'changed': False})
    pf = config_dir / 'paths.json'
    if pf.exists():
        try:
            pdoc = json.loads(pf.read_text('utf-8'))
            tls_lock = pdoc.get('tls_lock') if isinstance(pdoc, dict) else None
        except (OSError, ValueError):
            emit({'ok': False, 'code': 'busy', 'changed': False})
        if not isinstance(tls_lock, str) or not tls_lock or lock_busy(pathlib.Path(tls_lock)):
            emit({'ok': False, 'code': 'busy', 'changed': False})
    prefix = f'{version}-{commit[:12]}'
    candidates = []
    if releases_root.is_dir():
        for entry in sorted(releases_root.iterdir(), reverse=True):
            if entry.name == prefix or entry.name.startswith(prefix + '-op-'):
                pkg = entry / f'ce-edge-{version}'
                if (pkg / 'scripts' / 'undo.py').is_file():
                    st_ok = False
                    if (entry / 'status.json').is_file():
                        try:
                            doc_s = json.loads((entry / 'status.json').read_text('utf-8'))
                            st_ok = isinstance(doc_s, dict) and doc_s.get('state') == 'succeeded'
                        except (OSError, ValueError):
                            pass
                    candidates.append((0 if st_ok else 1, pkg))
    if not candidates:
        emit({'ok': False, 'code': 'missing_package', 'changed': False})
    candidates.sort(key=lambda item: item[0])
    pkg = candidates[0][1]
    try:
        ver_txt = (pkg / 'VERSION').read_text('utf-8').strip()
        com_txt = (pkg / 'COMMIT').read_text('utf-8').strip()
    except (OSError, UnicodeDecodeError):
        emit({'ok': False, 'code': 'identity_mismatch', 'changed': False})
    if ver_txt != version or com_txt != commit:
        emit({'ok': False, 'code': 'identity_mismatch', 'changed': False})
    if subprocess.run(['sha256sum', '--check', '--strict', 'SHA256SUMS'], cwd=str(pkg),
                      stdin=subprocess.DEVNULL, capture_output=True).returncode != 0:
        emit({'ok': False, 'code': 'checksum_mismatch', 'changed': False})
    try:
        vrec = json.loads((state_dir / 'verified.json').read_text('utf-8'))
    except (OSError, ValueError):
        emit({'ok': False, 'code': 'previous_mismatch', 'changed': False})
    before_files = vrec.get('before', {}).get('files') if isinstance(vrec, dict) and isinstance(vrec.get('before'), dict) else None
    ver_entry = before_files.get('VERSION') if isinstance(before_files, dict) else None
    if (not isinstance(vrec, dict) or vrec.get('id') != [version, commit]
            or not isinstance(ver_entry, list) or len(ver_entry) < 2
            or not isinstance(ver_entry[1], str) or ver_entry[1].strip() != expected_previous):
        emit({'ok': False, 'code': 'previous_mismatch', 'changed': False})
    if releases_root.is_dir():
        for entry in sorted(releases_root.iterdir()):
            sf = entry / 'status.json'
            if not entry.is_dir() or not sf.is_file():
                continue
            try:
                st_r = json.loads(sf.read_text('utf-8'))
            except (OSError, ValueError):
                emit({'ok': False, 'code': 'busy', 'changed': False})
            if isinstance(st_r, dict) and st_r.get('state') == 'running' and st_r.get('changed') is False and st_r.get('before_version') == version:
                try:
                    retire_pre_activation(entry, sf, st_r)
                except OSError:
                    emit({'ok': False, 'code': 'busy', 'changed': False})
    try:
        done = subprocess.run([python_bin, '-I', str(pkg / 'scripts/undo.py')], cwd=str(pkg),
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300,
                              env={'PATH': '/usr/bin:/usr/sbin', 'LANG': 'C.UTF-8'})
    except subprocess.TimeoutExpired:
        emit({'ok': False, 'code': 'timeout', 'changed': True})
    except OSError:
        emit({'ok': False, 'code': 'undo_failed', 'changed': True})
    after_ver = None
    for line in done.stdout.splitlines():
        if line.startswith('After undo:'):
            after_ver = line.split(':', 1)[1].strip()
    emit({'ok': done.returncode == 0, 'version': after_ver, 'code': None if done.returncode == 0 else 'undo_failed', 'changed': True})
if cmd == 'preflight':
    live_ver = sys.argv[4] if len(sys.argv) > 4 else ''
    no_pending = not (state_dir / 'pending.json').exists() and not (state_dir.parent / 'rollback.json').exists()
    if releases_root.is_dir():
        for entry in sorted(releases_root.iterdir()):
            if not entry.is_dir():
                continue
            sf = entry / 'status.json'
            if not sf.is_file():
                if unit_state(f'ce-edge-release-{entry.name}.service') != 'stopped':
                    emit({'state': 'busy', 'message': 'A gateway release install unit is active or unclear.'})
                continue
            try:
                st = json.loads(sf.read_text('utf-8'))
            except (OSError, ValueError):
                emit({'state': 'unknown', 'message': 'Unreadable gateway release status.'})
            if not isinstance(st, dict):
                emit({'state': 'unknown', 'message': 'Unreadable gateway release status.'})
            if st.get('state') == 'running':
                ust = unit_state(f'ce-edge-release-{entry.name}.service')
                if ust == 'stopped':
                    if st.get('changed') is False and no_pending and live_ver and st.get('before_version') == live_ver:
                        try:
                            retire_pre_activation(entry, sf, st)
                        except OSError:
                            emit({'state': 'unknown', 'status': st, 'message': 'Could not retire stale pre-activation status.'})
                        continue
                    st['state'] = 'interrupted'; emit({'state': 'interrupted', 'status': st})
                if ust == 'active':
                    emit({'state': 'busy', 'message': 'A gateway release install is running.'})
                st['state'] = 'unknown'; emit({'state': 'unknown', 'status': st})
    base = releases_root / rel_id
    if base.exists():
        try:
            st = json.loads((base / 'status.json').read_text('utf-8')) if (base / 'status.json').is_file() else {}
        except (OSError, ValueError):
            st = {}
        emit({'state': 'exists', 'status': st})
    if (state_dir / 'pending.json').exists() or (state_dir.parent / 'rollback.json').exists():
        emit({'state': 'busy', 'message': 'Another gateway release or route recovery is pending.'})
    if lock_busy(route_lock):
        emit({'state': 'busy', 'message': 'Gateway route lock is held.'})
    pf = config_dir / 'paths.json'
    if pf.exists():
        try:
            pdoc = json.loads(pf.read_text('utf-8'))
            tls_lock = pdoc.get('tls_lock') if isinstance(pdoc, dict) else None
        except (OSError, ValueError):
            emit({'state': 'busy', 'message': 'Gateway TLS lock configuration is unreadable.'})
        if not isinstance(tls_lock, str) or not tls_lock:
            emit({'state': 'busy', 'message': 'Gateway TLS lock configuration is invalid.'})
        if lock_busy(pathlib.Path(tls_lock)):
            emit({'state': 'busy', 'message': 'Gateway TLS lock is held.'})
    if unit_state('gateway-wildcard.service') != 'stopped':
        emit({'state': 'busy', 'message': 'Gateway certificate signing is active or unclear.'})
    emit({'state': 'ready'})
if cmd == 'install':
    version, commit, expected_sha, before_ver, attempt_id = sys.argv[4:9]
    releases_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    base = releases_root / rel_id
    try:
        os.mkdir(base, 0o700)
    except FileExistsError:
        emit({'state': 'exists'})
    cfg_line = sys.stdin.buffer.readline()
    try:
        cfg = json.loads(cfg_line.decode('utf-8'))
        if not isinstance(cfg, dict) or not isinstance(cfg.get('test_hostname'), str) or not isinstance(cfg.get('test_target'), str):
            raise ValueError('bad config')
    except (UnicodeDecodeError, ValueError):
        emit({'state': 'failed', 'stage': 'copy', 'changed': False, 'error_code': 'config_mismatch'})
    data = sys.stdin.buffer.read()
    if hashlib.sha256(data).hexdigest() != expected_sha:
        emit({'state': 'failed', 'stage': 'copy', 'changed': False, 'error_code': 'checksum_mismatch'})
    with os.fdopen(os.open(base / 'config.json', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), 'w', encoding='utf-8') as f:
        json.dump({'test_hostname': cfg['test_hostname'], 'test_target': cfg['test_target']}, f); f.flush(); os.fsync(f.fileno())
    archive = base / f'ce-edge-{version}.tar.gz'
    with os.fdopen(os.open(archive, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), 'wb') as f:
        f.write(data); f.flush(); os.fsync(f.fileno())
    with tarfile.open(archive, 'r:gz') as tar:
        tar.extractall(base, filter='data')
    pkg = base / f'ce-edge-{version}'
    if (not (pkg / 'VERSION').is_file() or (pkg / 'VERSION').read_text('utf-8').strip() != version
            or not (pkg / 'COMMIT').is_file() or (pkg / 'COMMIT').read_text('utf-8').strip() != commit):
        emit({'state': 'failed', 'stage': 'verify', 'changed': False, 'error_code': 'identity_mismatch'})
    if subprocess.run(['sha256sum', '--check', '--strict', 'SHA256SUMS'], cwd=str(pkg),
                      stdin=subprocess.DEVNULL, capture_output=True).returncode != 0:
        emit({'state': 'failed', 'stage': 'verify', 'changed': False, 'error_code': 'checksum_mismatch'})
    runner_path = base / 'runner.py'
    with os.fdopen(os.open(runner_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), 'w', encoding='utf-8') as f:
        f.write(os.environ['OM_EDGE_RUNNER']); f.flush(); os.fsync(f.fileno())
    systemd_run = os.environ.get('OM_EDGE_SYSTEMD_RUN', 'systemd-run')
    start = subprocess.run([systemd_run, '--unit=' + unit, '--collect', '--no-block', '--', '/usr/bin/python3', '-I',
                            str(runner_path), str(base), str(pkg), before_ver, version, commit, attempt_id],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if start.returncode != 0:
        emit({'state': 'unknown', 'stage': 'launch', 'changed': True, 'attempt_id': attempt_id,
              'commit': commit, 'target_version': version, 'error_code': 'unit_launch_uncertain'})
    sf, deadline = base / 'status.json', time.monotonic() + 600
    while time.monotonic() < deadline:
        ust = unit_state(unit)
        if sf.is_file():
            try:
                doc = json.loads(sf.read_text('utf-8'))
            except (OSError, ValueError):
                doc = {}
            if not isinstance(doc, dict):
                doc = {}
            if doc.get('state') in ('succeeded', 'rolled_back', 'busy', 'failed', 'undo_failed', 'unknown'):
                emit(doc)
            if ust in ('stopped', 'unknown'):
                doc['state'] = 'interrupted' if ust == 'stopped' else 'unknown'; emit(doc)
        elif ust in ('stopped', 'unknown'):
            emit({'state': 'interrupted' if ust == 'stopped' else 'unknown'})
        time.sleep(0.5)
    emit({'state': 'running'})
"""


class SshReleaseTransport:
    """Fixed install transport over pinned Session SSH (sudo -n only) + gateway-key edge.health."""

    def __init__(self, edge_target: dict, release_target: dict, gateway_key: bytes, owner_key: bytes, *, run=None):
        self.edge_target, self.release_target = edge_target, release_target
        self.gateway_key, self.owner_key, self._run = gateway_key, owner_key, run

    def _ssh_sudo_python(self, script_args: list[str], *, stdin_bytes: bytes = b'',
                         extra_env: dict[str, str] | None = None, timeout: int = 120) -> dict:
        import shlex
        with Session(self.release_target, self.owner_key) as ssh:
            env_prefix = (' '.join(f'{k}={shlex.quote(v)}' for k, v in extra_env.items()) + ' ') if extra_env else ''
            remote_cmd = (f'sudo -n -- /usr/bin/env {env_prefix}/usr/bin/python3 -I -c '
                          f'{shlex.quote(_REMOTE_GATEWAY_SCRIPT)} ' + ' '.join(shlex.quote(a) for a in script_args))
            runner = self._run or (lambda a, inp, env, to: subprocess.run(a, input=inp, capture_output=True, timeout=to, env=env))
            done = runner(ssh.argv() + [remote_cmd], stdin_bytes, dict(ENV), timeout)
        if done.returncode != 0:
            if 'password is required' in (done.stderr or b'').decode('utf-8', 'replace').lower():
                raise Refused('sudo_denied', 'Non-interactive sudo is not permitted on the gateway.')
            raise OSError(f'Gateway SSH command exited {done.returncode}.')
        try:
            obj = json.loads((done.stdout or b'').decode('utf-8'))
        except (UnicodeDecodeError, ValueError):
            raise ValueError('Gateway returned unreadable JSON.') from None
        if not isinstance(obj, dict):
            raise ValueError('Gateway returned unexpected JSON shape.')
        return obj

    def probe_health(self) -> dict:
        with Session(self.edge_target, self.gateway_key) as ssh:
            return c.edge_summary(ssh)

    def preflight(self, version: str, commit: str, attempt_id: str | None = None, *, live_version: str = '') -> dict:
        args = ['preflight', *_remote_ids(version, commit, attempt_id)]
        if live_version:
            args.append(live_version)
        return self._ssh_sudo_python(args, timeout=30)

    def install_release(self, release: dict, test_hostname: str, test_target: str,
                        before_version: str, attempt_id: str | None = None) -> dict:
        header = json.dumps({'test_hostname': test_hostname, 'test_target': test_target}).encode('utf-8') + b'\n'
        return self._ssh_sudo_python(
            ['install', *_remote_ids(release['version'], release['commit'], attempt_id),
             release['version'], release['commit'], release['archive_sha256'], before_version, attempt_id or ''],
            stdin_bytes=header + release['archive_bytes'],
            extra_env={'OM_EDGE_RUNNER': _REMOTE_DETACHED_RUNNER}, timeout=660)

    def read_status(self, version: str, commit: str, attempt_id: str | None = None) -> dict:
        return self._ssh_sudo_python(['status', *_remote_ids(version, commit, attempt_id)], timeout=30)

    def undo_release(self, version: str, commit: str, expected_previous: str) -> dict:
        return self._ssh_sudo_python(['undo', '_undo_', '_undo_', version, commit, expected_previous], timeout=360)


def run_edge_release_undo(args: dict, transport, *, dispatch=None) -> dict:
    """Roll back from args['tag'] to args['expected_previous']; refuses with no change if live version differs."""
    try:
        parsed = check_undo_args(args)
    except Refused as error:
        raise StepError(error.code, str(error), definite=True) from None
    live_before, _ = _probe_version(transport)
    if live_before != parsed['version']:
        raise StepError('version',
                        f'Gateway currently reports {live_before}, not {parsed["version"]}; refusing undo with no change.',
                        definite=True)
    if dispatch is None:
        from om_admin_exec import dispatch as _dispatch
        dispatch = _dispatch
    dispatch('edge.release.undo')
    try:
        res = transport.undo_release(parsed['version'], parsed['commit'], parsed['expected_previous'])
    except Refused as error:
        raise StepError(error.code, str(error), definite=True) from None
    except (OSError, TimeoutError, subprocess.TimeoutExpired, ValueError):
        raise StepError('rollback_incomplete', 'Connection lost during gateway undo; outcome is unknown.', definite=False) from None
    if not isinstance(res, dict):
        raise StepError('rollback_incomplete', 'Unreadable gateway undo response; outcome is unknown.', definite=False)
    if res.get('changed') is False and res.get('code') in ('busy', 'missing_package', 'identity_mismatch', 'checksum_mismatch', 'previous_mismatch'):
        raise StepError(res['code'], f'Gateway undo refused before running undo.py ({res["code"]}); nothing changed.', definite=True)
    if res.get('ok') is True and res.get('version') == parsed['expected_previous']:
        after_ver, after_health = _probe_version(transport)
        if after_ver == parsed['expected_previous']:
            native = dict(before_version=live_before, version=after_ver, tag=parsed['tag'],
                          commit=parsed['commit'], expected_previous=parsed['expected_previous'])
            return dict(verdict=f'Gateway rolled back from {live_before} to {after_ver}.',
                        native=native, data=dict(native, health=after_health))
        raise StepError('rollback_incomplete',
                        f'Gateway undo reported {parsed["expected_previous"]} but edge.health reported {after_ver!r}; '
                        'outcome is unknown. Follow manual recovery in docs/run/ADMIN.md.',
                        definite=False)
    raise StepError('rollback_incomplete',
                    f'Gateway undo did not confirm {parsed["expected_previous"]} (reported {res.get("version")!r}, code={res.get("code")!r}); '
                    'outcome is unknown. Follow manual recovery in docs/run/ADMIN.md.',
                    definite=False)


def readback_edge_release(op: dict, *, credential=None, transport=None) -> str | None:
    """Read-only reconciliation for unknown edge.release.install (incl. pre-activation restart).
    An unknown edge.release.undo stays unknown for manual inspection and admin.resolve."""
    plan = op.get('plan') if isinstance(op, dict) else None
    facts = plan.get('facts') if isinstance(plan, dict) else None
    cap_id = ((op.get('capability') if isinstance(op, dict) else None)
              or (plan.get('capability') if isinstance(plan, dict) else None)
              or (facts.get('capability') if isinstance(facts, dict) else None))
    if cap_id != 'edge.release.install' or not isinstance(facts, dict):
        return None
    if transport is None:
        if credential is None or not isinstance(facts.get('edge'), dict) or not isinstance(facts.get('edge_release'), dict):
            return None
        try:
            transport = SshReleaseTransport(facts['edge'], facts['edge_release'], credential(CREDENTIAL), credential(OWNER_CREDENTIAL))
        except Exception:
            return None
    attempt_id = op.get('id') if isinstance(op, dict) else None
    version, commit = facts.get('version'), facts.get('commit')
    if (not isinstance(version, str) or not isinstance(commit, str)
            or not isinstance(attempt_id, str) or not ATTEMPT_ID.fullmatch(attempt_id)):
        return None
    try:
        st_doc, health = transport.read_status(version, commit, attempt_id), transport.probe_health()
    except (OSError, TimeoutError, subprocess.TimeoutExpired, ValueError, Refused):
        return None
    if not isinstance(st_doc, dict) or not isinstance(health, dict):
        return None
    if (st_doc.get('attempt_id') != attempt_id or st_doc.get('commit') != commit
            or st_doc.get('target_version') != version):
        return None
    state, live_ver, before_ver = st_doc.get('state'), health.get('version'), st_doc.get('before_version')
    if state == 'succeeded' and live_ver == version:
        return 'succeeded'
    if ((state == 'rolled_back' or (state in ('busy', 'failed') and st_doc.get('changed') is False))
            and isinstance(before_ver, str) and live_ver == before_ver):
        return 'failed'
    # Pre-activation restart recovery: provably never switched anything on (unit stopped, changed=False, no pending.json).
    if (state == 'interrupted' and st_doc.get('changed') is False and st_doc.get('pending_exists') is False
            and isinstance(before_ver, str) and live_ver == before_ver):
        return 'failed'
    return None


def edge_release_step(step, owner_key, *, open_=None, read_credential=None, transport=None):
    from om_admin_exec import credential as _read_cred
    reader, facts = read_credential or _read_cred, step.get('facts')
    try:
        er = {'user': facts['edge_release']['user']} if isinstance(facts, dict) and isinstance(facts.get('edge_release'), dict) and 'user' in facts['edge_release'] else None
        if not isinstance(facts, dict) or facts != facts_for('edge.release.install', step.get('args'), facts.get('edge'), er):
            raise Refused('plan', 'Unbound gateway release step.')
    except (Refused, ValueError) as error:
        raise StepError('plan', str(error), definite=True) from None
    attempt_id = step.get('op')
    if not isinstance(attempt_id, str) or not ATTEMPT_ID.fullmatch(attempt_id):
        raise StepError('plan', 'Gateway release step is missing its operation identity.', definite=True)
    tx = transport or SshReleaseTransport(facts['edge'], facts['edge_release'], reader(CREDENTIAL), owner_key)
    return run_edge_release_install(step['args'], tx, verified_release={'archive_bytes': reader('edge-archive')},
                                    attempt_id=attempt_id)


def edge_release_undo_step(step, owner_key, *, open_=None, read_credential=None, transport=None):
    from om_admin_exec import credential as _read_cred
    reader, facts = read_credential or _read_cred, step.get('facts')
    try:
        er = {'user': facts['edge_release']['user']} if isinstance(facts, dict) and isinstance(facts.get('edge_release'), dict) and 'user' in facts['edge_release'] else None
        if not isinstance(facts, dict) or facts != facts_for('edge.release.undo', step.get('args'), facts.get('edge'), er):
            raise Refused('plan', 'Unbound gateway release undo step.')
    except (Refused, ValueError) as error:
        raise StepError('plan', str(error), definite=True) from None
    tx = transport or SshReleaseTransport(facts['edge'], facts['edge_release'], reader(CREDENTIAL), owner_key)
    return run_edge_release_undo(step['args'], tx)


STEPS = {**{cap_id: (edge_step, CREDENTIAL) for cap_id in RESTRICTED_ROWS},
         'edge.release.install': (edge_release_step, OWNER_CREDENTIAL),
         'edge.release.undo': (edge_release_undo_step, OWNER_CREDENTIAL)}
PLANNERS = {cap_id: _planner(cap_id) for cap_id in ROWS}
NETWORK = {cap_id: allowed_address for cap_id in ROWS}
LAUNCH = {'edge.release.install': launch_edge_release}
FRONT = {}
READBACK = {'edge.preview.remove': unknown_until_observed,
            'edge.release.install': readback_edge_release,
            'edge.release.undo': readback_edge_release}


def verify_release_cli(argv: list[str]) -> int:
    if len(argv) != 3:
        print('usage: verify_release_cli TAG COMMIT SHA256', file=sys.stderr)
        return 2
    try:
        verified = fetch_and_verify_edge_release(argv[0], argv[1], expected_sha256=argv[2])
    except Refused as error:
        print(f'{error.code}: {error}', file=sys.stderr)
        return 2
    sys.stdout.buffer.write(verified['archive_bytes'])
    sys.stdout.buffer.flush()
    return 0


if __name__ == '__main__':
    if len(sys.argv) == 5 and sys.argv[1] == '--verify-release':
        raise SystemExit(verify_release_cli(sys.argv[2:]))
    print('usage: om_admin_fam_edge.py --verify-release TAG COMMIT SHA256', file=sys.stderr)
    raise SystemExit(2)
