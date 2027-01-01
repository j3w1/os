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
    """Owner SSH target for gateway release install/undo: reuses edge.address and edge.host_key."""
    target = check_target(edge)
    if edge_release is None:
        raise Refused('edge_release_not_configured',
                      'Gateway release updates are not configured: add edge_release {user} to /etc/om/admin.json '
                      'and configure gateway-owner-key in the secrets catalog.')
    if (not isinstance(edge_release, dict) or set(edge_release) != {'user'}
            or not isinstance(edge_release['user'], str) or not USER.fullmatch(edge_release['user'])):
        raise Refused('edge_policy', 'The policy\'s edge_release holds exactly a plain login user name.')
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
        if 'inet' in parts:
            idx = parts.index('inet')
            if idx + 1 < len(parts):
                raw = parts[idx + 1].split('/', 1)[0]
                try:
                    addrs.add(str(ipaddress.IPv4Address(raw)))
                except ValueError:
                    continue
    return addrs


def facts_for(cap_id, args, edge, edge_release=None, *, allowed_addresses=None):
    target = check_target(edge)
    if cap_id == 'edge.preview.remove':
        if not isinstance(args, dict) or set(args) != {'id'}:
            raise Refused('format', 'An exact preview hostname is required.')
        host = c.preview_hostname(args['id'])
        return dict(edge=target, api_version=c.EDGE_API, capability=cap_id, hostname=host)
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
                allowed = ctx.get('local_addresses')
                if allowed is None:
                    allowed = local_ipv4_addresses()
                return facts_for(cap_id, args, policy.get('edge'), policy.get('edge_release'),
                                 allowed_addresses=allowed)
            if cap_id == 'edge.release.undo':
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


# ---------- ce-edge release verification and orchestration ----------

EDGE_RELEASE_REPO = 'j3w1/ce-edge'
EDGE_RELEASE_WORKFLOW = 'j3w1/ce-edge/.github/workflows/cut-release.yml'
EDGE_RELEASE_SOURCE_REF = 'refs/heads/main'
EDGE_RELEASE_TAG = re.compile(r'v(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\Z')
EDGE_RELEASE_VERSION = re.compile(r'(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\Z')
SHA1_HEX = re.compile(r'[0-9a-f]{40}\Z')
SHA256_HEX = re.compile(r'[0-9a-f]{64}\Z')
ASSET_DIGEST = re.compile(r'sha256:([0-9a-f]{64})\Z')
BODY_DIGEST = re.compile(r'^SHA256 ([0-9a-f]{64})\s*$', re.MULTILINE)
EDGE_RELEASE_PORT = re.compile(r'[1-9][0-9]{0,4}\Z')
MIN_EDGE_VERSION = (0, 1, 2)
MAX_EDGE_ARCHIVE = 32 * 1024 * 1024
MAX_EDGE_UNPACKED = 64 * 1024 * 1024
MAX_EDGE_METADATA = 2 * 1024 * 1024
EDGE_RELEASE_SCRIPTS = (
    'scripts/install.py',
    'scripts/check.py',
    'scripts/switch-on.py',
    'scripts/try.py',
    'scripts/undo.py',
)
CURL = '/usr/bin/curl'
GH = '/usr/bin/gh'


def parse_edge_version(value) -> tuple[int, int, int]:
    """Parse a strict X.Y.Z gateway release version."""
    m = EDGE_RELEASE_VERSION.fullmatch(value) if isinstance(value, str) else None
    if not m:
        raise Refused('version', 'Invalid gateway release version.')
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def check_edge_upgrade(installed_version, target_version) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    """Allow only upward updates from an installed gateway version >= 0.1.2."""
    target = parse_edge_version(target_version)
    if target < MIN_EDGE_VERSION:
        raise Refused('version', 'Gateway release target must be 0.1.2 or newer.')
    installed = parse_edge_version(installed_version)
    if installed < MIN_EDGE_VERSION:
        raise Refused('version', 'Installed gateway version must be 0.1.2 or newer before automatic update.')
    if target <= installed:
        raise Refused('version', f'Refusing non-upgrade from {installed_version} to {target_version}.')
    return installed, target


def check_test_target(target, *, allowed_addresses=None) -> str:
    """Validate a strict IPv4:port live-test target belonging to this host when addresses are supplied."""
    if not isinstance(target, str) or target.count(':') != 1:
        raise Refused('test_target', 'test_target must be an IPv4:port string.')
    host, port_text = target.split(':', 1)
    try:
        addr = ipaddress.IPv4Address(host)
    except ValueError:
        raise Refused('test_target', 'test_target host must be an IPv4 address.') from None
    if str(addr) != host or not EDGE_RELEASE_PORT.fullmatch(port_text):
        raise Refused('test_target', 'test_target must use canonical IPv4 and a valid port (1-65535).')
    port = int(port_text)
    if not 1 <= port <= 65535:
        raise Refused('test_target', 'test_target port must be between 1 and 65535.')
    if allowed_addresses is not None:
        allowed = set()
        for entry in allowed_addresses:
            try:
                allowed.add(str(ipaddress.IPv4Address(entry)))
            except ValueError:
                continue
        if str(addr) not in allowed:
            raise Refused('test_target', 'test_target must use an address of this machine.')
    return f'{addr}:{port}'


def check_release_args(args, *, allowed_addresses=None) -> dict:
    """Validate the exact arguments for a gateway release install."""
    expected_keys = {'tag', 'commit', 'archive_sha256', 'test_hostname', 'test_target'}
    if not isinstance(args, dict) or set(args) != expected_keys:
        raise Refused('format', 'Gateway release install requires exactly tag, commit, archive_sha256, '
                                'test_hostname and test_target.')
    tag = args['tag']
    if not isinstance(tag, str) or not EDGE_RELEASE_TAG.fullmatch(tag):
        raise Refused('format', 'tag must be a full release tag like v0.1.4.')
    version = tag[1:]
    if parse_edge_version(version) < MIN_EDGE_VERSION:
        raise Refused('version', 'Gateway release target must be 0.1.2 or newer.')
    commit = args['commit']
    if not isinstance(commit, str) or not SHA1_HEX.fullmatch(commit):
        raise Refused('format', 'commit must be a full 40-character lowercase hex SHA.')
    archive_sha256 = args['archive_sha256']
    if not isinstance(archive_sha256, str) or not SHA256_HEX.fullmatch(archive_sha256):
        raise Refused('format', 'archive_sha256 must be a 64-character lowercase hex SHA-256 digest.')
    try:
        test_hostname = c.preview_hostname(args['test_hostname'])
    except (TypeError, ValueError):
        raise Refused('format', 'test_hostname must be a valid preview hostname.') from None
    test_target = check_test_target(args['test_target'], allowed_addresses=allowed_addresses)
    return dict(tag=tag, version=version, commit=commit, archive_sha256=archive_sha256,
                test_hostname=test_hostname, test_target=test_target)


def check_undo_args(args) -> dict:
    """Validate the exact arguments for a fixed gateway release undo."""
    if not isinstance(args, dict) or set(args) != {'tag', 'commit', 'expected_previous'}:
        raise Refused('format', 'Gateway release undo requires exactly tag, commit and expected_previous.')
    tag = args['tag']
    if not isinstance(tag, str) or not EDGE_RELEASE_TAG.fullmatch(tag):
        raise Refused('format', 'tag must be a full release tag like v0.1.4.')
    version = tag[1:]
    target_ver = parse_edge_version(version)
    if target_ver < MIN_EDGE_VERSION:
        raise Refused('version', 'Gateway release target must be 0.1.2 or newer.')
    commit = args['commit']
    if not isinstance(commit, str) or not SHA1_HEX.fullmatch(commit):
        raise Refused('format', 'commit must be a full 40-character lowercase hex SHA.')
    prev = args['expected_previous']
    prev_ver = parse_edge_version(prev)
    if prev_ver < MIN_EDGE_VERSION:
        raise Refused('version', 'expected_previous must be 0.1.2 or newer.')
    if prev_ver >= target_ver:
        raise Refused('version', f'expected_previous ({prev}) must be older than {version}.')
    return dict(tag=tag, version=version, commit=commit, expected_previous=prev)


def _curl_public(url: str, *, max_bytes: int, timeout: int) -> bytes:
    argv = [CURL, '--disable', '--fail', '--silent', '--location', '--proto', '=https',
            '--max-filesize', str(max_bytes), url]
    try:
        done = subprocess.run(argv, input=b'', capture_output=True, timeout=timeout, env=dict(ENV))
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Refused('download', f'GitHub release fetch failed ({type(exc).__name__}).') from None
    if done.returncode != 0:
        raise Refused('download', f'GitHub release fetch failed (exit {done.returncode}).')
    if len(done.stdout) > max_bytes:
        raise Refused('download', 'GitHub release response exceeded size limit.')
    return done.stdout


def _gh_verify_attestation(archive_path: str, commit: str, *, tmp_dir: str, bundle_path: str | None = None) -> list:
    argv = [GH, 'attestation', 'verify', archive_path, '--hostname', 'github.com',
            '--repo', EDGE_RELEASE_REPO, '--signer-workflow', EDGE_RELEASE_WORKFLOW,
            '--source-ref', EDGE_RELEASE_SOURCE_REF, '--source-digest', commit,
            '--deny-self-hosted-runners', '--format', 'json']
    if bundle_path:
        argv[4:4] = ['--bundle', bundle_path]
    env = dict(ENV, HOME=tmp_dir, XDG_CACHE_HOME=tmp_dir)
    try:
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=120, env=env)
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
        result = proof.get('verificationResult') if isinstance(proof, dict) else None
        statement = result.get('statement') if isinstance(result, dict) else None
        subjects = statement.get('subject') if isinstance(statement, dict) else None
        if isinstance(subjects, list) and any(
                isinstance(s, dict) and isinstance(s.get('digest'), dict)
                and s['digest'].get('sha256') == expected_sha256 for s in subjects):
            return True
    return False


def verify_edge_archive(data: bytes, version: str, commit: str) -> dict:
    """Inspect a ce-edge tar.gz archive in memory: safe paths, VERSION, COMMIT, SHA256SUMS and scripts."""
    prefix = f'ce-edge-{version}/'
    files: dict[str, bytes] = {}
    total_bytes = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as tar:
            for member in tar.getmembers():
                name = member.name.rstrip('/') if member.isdir() else member.name
                if name == prefix[:-1] and member.isdir():
                    continue
                if not name.startswith(prefix):
                    raise Refused('archive', 'Archive contains an entry outside the release directory.')
                rel = name[len(prefix):]
                parts = rel.split('/')
                if not rel or any(p in ('', '.', '..') for p in parts):
                    raise Refused('archive', 'Archive contains an unsafe path.')
                if member.isdir():
                    continue
                if not member.isreg() or member.issym() or member.islnk():
                    raise Refused('archive', 'Archive contains a non-regular entry.')
                if rel in files:
                    raise Refused('archive', f'Archive contains duplicate entry: {rel}')
                if member.size < 0 or total_bytes + member.size > MAX_EDGE_UNPACKED:
                    raise Refused('archive', 'Release archive exceeds maximum unpacked size.')
                extracted = tar.extractfile(member)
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

    for required in ('VERSION', 'COMMIT', 'SHA256SUMS') + EDGE_RELEASE_SCRIPTS:
        if required not in files:
            raise Refused('archive', f'Release archive is missing {required}.')
    try:
        archive_version = files['VERSION'].decode('utf-8').strip()
        archive_commit = files['COMMIT'].decode('utf-8').strip()
        sums_text = files['SHA256SUMS'].decode('utf-8')
    except UnicodeDecodeError:
        raise Refused('archive', 'Release archive identity files are not valid UTF-8.') from None
    if archive_version != version:
        raise Refused('archive', 'Archive VERSION does not match the requested release tag.')
    if archive_commit != commit:
        raise Refused('archive', 'Archive COMMIT does not match the requested commit.')

    expected_sums: dict[str, str] = {}
    for line in sums_text.splitlines():
        if not line:
            continue
        if '  ' not in line:
            raise Refused('archive', 'Malformed SHA256SUMS entry in release archive.')
        digest, rel = line.split('  ', 1)
        if not SHA256_HEX.fullmatch(digest) or not rel or rel in expected_sums:
            raise Refused('archive', 'Invalid or duplicate SHA256SUMS entry in release archive.')
        if any(p in ('', '.', '..') for p in rel.split('/')):
            raise Refused('archive', 'Unsafe path in archive SHA256SUMS.')
        expected_sums[rel] = digest
    if not expected_sums:
        raise Refused('archive', 'Archive SHA256SUMS is empty.')

    actual_files = {k for k in files if k != 'SHA256SUMS'}
    if set(expected_sums) != actual_files:
        raise Refused('archive', 'Archive contents do not match SHA256SUMS.')
    for rel, digest in expected_sums.items():
        if hashlib.sha256(files[rel]).hexdigest() != digest:
            raise Refused('checksum', f'Archive member SHA-256 mismatch for {rel}.')
    return {'files': len(actual_files)}


def fetch_and_verify_edge_release(tag: str, commit: str, *, expected_sha256: str | None = None,
                                  fetch_bytes=None, verify_attestation=None, tmp_dir=None) -> dict:
    """Download one j3w1/ce-edge release and verify its SHA-256, GitHub provenance and archive contents."""
    if not isinstance(tag, str) or not EDGE_RELEASE_TAG.fullmatch(tag):
        raise Refused('format', 'tag must be a full release tag like v0.1.4.')
    version = tag[1:]
    if parse_edge_version(version) < MIN_EDGE_VERSION:
        raise Refused('version', 'Gateway release target must be 0.1.2 or newer.')
    if not isinstance(commit, str) or not SHA1_HEX.fullmatch(commit):
        raise Refused('format', 'commit must be a full 40-character lowercase hex SHA.')
    if expected_sha256 is not None and (not isinstance(expected_sha256, str) or not SHA256_HEX.fullmatch(expected_sha256)):
        raise Refused('format', 'archive_sha256 must be a 64-character lowercase hex SHA-256 digest.')

    reader = fetch_bytes or (lambda url, *, max_bytes, timeout: _curl_public(url, max_bytes=max_bytes, timeout=timeout))
    verifier = verify_attestation or _gh_verify_attestation

    def read_json_url(url: str) -> dict:
        raw = reader(url, max_bytes=MAX_EDGE_METADATA, timeout=30)
        try:
            obj = json.loads(raw.decode('utf-8'))
        except (UnicodeDecodeError, ValueError):
            raise Refused('download', 'GitHub release metadata was unreadable.') from None
        if not isinstance(obj, dict):
            raise Refused('download', 'GitHub release metadata had an unexpected shape.')
        return obj

    release = read_json_url(f'https://api.github.com/repos/{EDGE_RELEASE_REPO}/releases/tags/{tag}')
    if release.get('draft') is not False or release.get('tag_name') != tag:
        raise Refused('release', f'Missing, draft or mismatched release for {tag}.')
    archive_name = f'ce-edge-{version}.tar.gz'
    assets = release.get('assets')
    if (not isinstance(assets, list) or len(assets) != 1 or not isinstance(assets[0], dict)
            or assets[0].get('name') != archive_name or assets[0].get('state') != 'uploaded'):
        raise Refused('release', f'Expected exactly one uploaded archive named {archive_name}.')
    digest_match = ASSET_DIGEST.fullmatch(str(assets[0].get('digest') or ''))
    if not digest_match:
        raise Refused('checksum', f'Missing or invalid release SHA-256 for {archive_name}.')
    github_sha256 = digest_match.group(1)
    if expected_sha256 is not None and github_sha256 != expected_sha256:
        raise Refused('checksum', 'Confirmed archive_sha256 does not match the GitHub release asset digest.')
    body = release.get('body')
    if isinstance(body, str):
        sha_lines = [line.strip() for line in body.splitlines() if line.strip().startswith('SHA256')]
        body_digests = []
        for line in sha_lines:
            m = BODY_DIGEST.fullmatch(line)
            if not m:
                raise Refused('checksum', 'Malformed SHA256 declaration in release notes.')
            body_digests.append(m.group(1))
        if body_digests and (len(set(body_digests)) != 1 or body_digests[0] != github_sha256):
            raise Refused('checksum', 'Release notes SHA-256 does not match the release asset digest.')

    ref = read_json_url(f'https://api.github.com/repos/{EDGE_RELEASE_REPO}/git/ref/tags/{tag}')
    obj = ref.get('object') if isinstance(ref, dict) else None
    if (ref.get('ref') != f'refs/tags/{tag}' or not isinstance(obj, dict)
            or obj.get('type') != 'commit' or obj.get('sha') != commit):
        raise Refused('release', f'Release tag {tag} does not point to commit {commit}.')

    archive_url = f'https://github.com/{EDGE_RELEASE_REPO}/releases/download/{tag}/{archive_name}'
    data = reader(archive_url, max_bytes=MAX_EDGE_ARCHIVE, timeout=180)
    if not isinstance(data, bytes) or not data:
        raise Refused('download', 'Release archive download returned no bytes.')
    if hashlib.sha256(data).hexdigest() != github_sha256:
        raise Refused('checksum', 'Release archive SHA-256 mismatch. Nothing copied to the gateway.')

    bundle_bytes = None
    if verify_attestation is None:
        att_doc = read_json_url(
            f'https://api.github.com/repos/{EDGE_RELEASE_REPO}/attestations/sha256:{github_sha256}'
        )
        rows = att_doc.get('attestations')
        bundles = [r['bundle'] for r in rows if isinstance(r, dict) and isinstance(r.get('bundle'), dict)] if isinstance(rows, list) else []
        if not bundles:
            raise Refused('provenance', 'GitHub returned no build attestation bundle for this archive.')
        bundle_bytes = ('\n'.join(json.dumps(b, separators=(',', ':')) for b in bundles) + '\n').encode('utf-8')

    folder = tempfile.mkdtemp(prefix='ce-edge-release-', dir=tmp_dir or TMP)
    archive_path = os.path.join(folder, archive_name)
    bundle_path = os.path.join(folder, 'attestations.jsonl') if bundle_bytes is not None else None
    try:
        _write_private(archive_path, data)
        if bundle_path is not None:
            _write_private(bundle_path, bundle_bytes)
            proofs = verifier(archive_path, commit, tmp_dir=folder, bundle_path=bundle_path)
        else:
            proofs = verifier(archive_path, commit, tmp_dir=folder)
        if not _attestation_covers(proofs, github_sha256):
            raise Refused('provenance', 'GitHub build attestation does not cover this archive.')
        with open(archive_path, 'rb') as f:
            if f.read() != data:
                raise Refused('checksum', 'Archive changed during provenance verification.')
    finally:
        shutil.rmtree(folder, ignore_errors=True)

    archive_info = verify_edge_archive(data, version, commit)
    return dict(tag=tag, version=version, commit=commit, archive_name=archive_name,
                archive_sha256=github_sha256, archive_bytes=data, files=archive_info['files'])


def _probe_version(transport) -> tuple[str, dict]:
    try:
        health = transport.probe_health()
    except (OSError, TimeoutError, ValueError, Refused) as exc:
        raise StepError('gateway', f'Could not read gateway health: {exc}', definite=False) from None
    version = health.get('version') if isinstance(health, dict) else None
    if not isinstance(version, str) or not version:
        raise StepError('gateway', 'Gateway health returned no version.', definite=False)
    return version, health


def _undo_and_verify(transport, release: dict, before_version: str, *, cause: str) -> None:
    """Run undo.py until it reports before_version (bounded), then verify via edge.health."""
    last_reported = None
    for _ in range(2):
        try:
            undo_res = transport.undo_release(release['version'], release['commit'], before_version)
        except (OSError, TimeoutError, ValueError, Refused) as exc:
            raise StepError('rollback_incomplete',
                            f'{cause}; undo failed ({exc}). Inspect gateway state before retrying.',
                            definite=False) from None
        if isinstance(undo_res, dict) and undo_res.get('ok') is True:
            last_reported = undo_res.get('version')
            if last_reported == before_version:
                break
    else:
        raise StepError('rollback_incomplete',
                        f'{cause}; undo reported {last_reported!r} instead of {before_version}.',
                        definite=False)

    after_version, _ = _probe_version(transport)
    if after_version != before_version:
        raise StepError('rollback_incomplete',
                        f'{cause}; undo ran but edge.health reported {after_version} instead of {before_version}.',
                        definite=False)
    raise StepError('rolled_back',
                    f'{cause}; rolled back cleanly and verified gateway version {before_version}.',
                    definite=True,
                    data=dict(before_version=before_version, after_version=after_version,
                              tag=release['tag'], commit=release['commit']))


def _sanitize_status(raw) -> dict:
    """Keep only version/state/stage/error_code fields; never pass through addresses, hostnames or keys."""
    if not isinstance(raw, dict):
        return {}
    out = {}
    for key in ('schema', 'state', 'stage', 'changed', 'before_version', 'target_version',
                'after_version', 'error_code'):
        if key in raw:
            out[key] = raw[key]
    return out


def run_edge_release_install(args: dict, transport, *, allowed_addresses=None,
                             fetch_bytes=None, verify_attestation=None,
                             tmp_dir=None, dispatch=None, verified_release=None) -> dict:
    """Verify a j3w1/ce-edge release locally, install it through transport, undo on failure, and verify version."""
    try:
        parsed = check_release_args(args, allowed_addresses=allowed_addresses)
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
                fetch_bytes=fetch_bytes, verify_attestation=verify_attestation, tmp_dir=tmp_dir,
            )
    except Refused as error:
        raise StepError(error.code, str(error), definite=True) from None

    before_version, _ = _probe_version(transport)

    # Check gateway preflight (including cross-target interrupted state and active locks) before
    # upgrade rejection so an interrupted restart is always reported as interrupted, never version/busy.
    try:
        pre = transport.preflight(release['version'], release['commit'])
    except (OSError, TimeoutError, subprocess.TimeoutExpired, ValueError):
        raise StepError('gateway', 'Gateway preflight failed before copy.', definite=True) from None
    except Refused as error:
        raise StepError(error.code, str(error), definite=True) from None

    if not isinstance(pre, dict) or pre.get('state') != 'ready':
        state = pre.get('state') if isinstance(pre, dict) else 'preflight'
        if state == 'interrupted':
            raise StepError('interrupted',
                            'A previous gateway release install was interrupted. '
                            'Run edge.release.undo; do not start a new install on top.',
                            definite=True, data=_sanitize_status(pre.get('status') if isinstance(pre, dict) else None))
        msg = (pre.get('message') if isinstance(pre, dict) else None) or f'Gateway preflight refused ({state}).'
        raise StepError(state or 'preflight', msg, definite=True,
                        data=_sanitize_status(pre.get('status') if isinstance(pre, dict) else None) or None)

    try:
        check_edge_upgrade(before_version, release['version'])
    except Refused as error:
        raise StepError(error.code, str(error), definite=True) from None

    if dispatch is None:
        from om_admin_exec import dispatch as _dispatch
        dispatch = _dispatch
    dispatch('edge.release.install')

    try:
        outcome = transport.install_release(release, parsed['test_hostname'], parsed['test_target'], before_version)
    except (OSError, TimeoutError, subprocess.TimeoutExpired, ValueError):
        # Connection broke mid-flight: read back the self-completing remote runner's state if reachable.
        try:
            outcome = transport.read_status(release['version'], release['commit'])
        except (OSError, TimeoutError, subprocess.TimeoutExpired, ValueError):
            outcome = None
        if not isinstance(outcome, dict):
            raise StepError('gateway',
                            'Connection lost during gateway release install; remote state is unknown. '
                            'Inspect remote status and edge.health before retrying.',
                            definite=False) from None
        if outcome.get('state') == 'interrupted':
            raise StepError('interrupted',
                            'Gateway release install was interrupted (remote unit is no longer active). '
                            'Run edge.release.undo to restore the previous version.',
                            definite=True, data=_sanitize_status(outcome))
        if outcome.get('state') not in ('succeeded', 'rolled_back', 'busy', 'failed', 'undo_failed'):
            raise StepError('gateway',
                            'Connection lost during gateway release install; remote state is unknown. '
                            'Inspect remote status and edge.health before retrying.',
                            definite=False) from None

    if not isinstance(outcome, dict):
        raise StepError('gateway', 'Unreadable gateway install outcome.', definite=False)

    state = outcome.get('state')
    changed = outcome.get('changed', True)
    stage = outcome.get('stage') or 'unknown'
    cause = f'Gateway install failed at {stage}'

    if state == 'interrupted':
        raise StepError('interrupted',
                        'Gateway release install was interrupted. Run edge.release.undo to restore the previous version.',
                        definite=True, data=_sanitize_status(outcome))

    if state == 'exists':
        raise StepError('exists', 'Release directory already exists on gateway; nothing changed.', definite=True)

    if state == 'running':
        raise StepError('gateway',
                        'Gateway release install is still running; reconcile via readback before retrying.',
                        definite=False, data=_sanitize_status(outcome))

    if state == 'busy' and changed is False:
        raise StepError('busy', 'Gateway is busy; nothing changed.', definite=True)

    if state == 'succeeded':
        after_version, after_health = _probe_version(transport)
        if after_version != release['version']:
            _undo_and_verify(transport, release, before_version,
                             cause=f'Version readback reported {after_version} instead of {release["version"]}')
        native = dict(before_version=before_version, version=after_version,
                      tag=release['tag'], commit=release['commit'], archive_sha256=release['archive_sha256'])
        return dict(verdict=f'Gateway updated from {before_version} to {after_version}.',
                    native=native, data=dict(native, health=after_health))

    if state == 'rolled_back':
        after_version, _ = _probe_version(transport)
        if after_version == before_version:
            raise StepError('rolled_back',
                            f'{cause}; rolled back cleanly and verified gateway version {before_version}.',
                            definite=True,
                            data=dict(before_version=before_version, after_version=after_version,
                                      tag=release['tag'], commit=release['commit']))
        _undo_and_verify(transport, release, before_version, cause=cause)

    if state == 'failed' and changed is False:
        after_version, _ = _probe_version(transport)
        if after_version == before_version:
            raise StepError('failed', f'{cause}; nothing was installed (version remains {before_version}).',
                            definite=True)
        _undo_and_verify(transport, release, before_version, cause=cause)

    if state in ('failed', 'undo_failed') or (state == 'busy' and changed is True):
        _undo_and_verify(transport, release, before_version, cause=cause)

    raise StepError('gateway',
                    'Gateway returned an unrecognized install state; inspect remote status and edge.health before retrying.',
                    definite=False, data=_sanitize_status(outcome))


def run_edge_release_undo(args: dict, transport, *, dispatch=None) -> dict:
    """Fixed undo action: go back from args['tag'] to args['expected_previous'] when gateway matches."""
    try:
        parsed = check_undo_args(args)
    except Refused as error:
        raise StepError(error.code, str(error), definite=True) from None

    current_version, _ = _probe_version(transport)
    if current_version != parsed['version']:
        # Allow recovery of an interrupted pending-only stage (install.py wrote pending.json before
        # switch-on activated the new version, so edge.health still reports expected_previous).
        allow_pending_recovery = False
        if current_version == parsed['expected_previous']:
            try:
                st_doc = transport.read_status(parsed['version'], parsed['commit'])
            except (OSError, TimeoutError, subprocess.TimeoutExpired, ValueError):
                st_doc = None
            if (isinstance(st_doc, dict) and st_doc.get('state') == 'interrupted'
                    and st_doc.get('target_version') == parsed['version']
                    and st_doc.get('before_version') == parsed['expected_previous']):
                allow_pending_recovery = True
        if not allow_pending_recovery:
            raise StepError('version',
                            f'Gateway currently reports {current_version}, not {parsed["version"]}; refusing undo.',
                            definite=True)

    if dispatch is None:
        from om_admin_exec import dispatch as _dispatch
        dispatch = _dispatch
    dispatch('edge.release.undo')

    last_reported = None
    for _ in range(2):
        try:
            undo_res = transport.undo_release(parsed['version'], parsed['commit'], parsed['expected_previous'])
        except Refused as error:
            raise StepError(error.code, str(error), definite=True) from None
        except (OSError, TimeoutError, subprocess.TimeoutExpired, ValueError):
            raise StepError('rollback_incomplete',
                            'Gateway undo failed; inspect gateway state before retrying.',
                            definite=False) from None
        if isinstance(undo_res, dict) and undo_res.get('ok') is True:
            last_reported = undo_res.get('version')
            if last_reported == parsed['expected_previous']:
                break
        elif isinstance(undo_res, dict) and undo_res.get('code') in (
                'missing_package', 'identity_mismatch', 'predecessor_mismatch', 'busy'):
            code = undo_res['code']
            raise StepError(code,
                            f'Gateway undo refused before running undo.py ({code}).',
                            definite=True)
    else:
        raise StepError('rollback_incomplete',
                        f'Gateway undo reported {last_reported!r} instead of {parsed["expected_previous"]}.',
                        definite=False)

    after_version, after_health = _probe_version(transport)
    if after_version != parsed['expected_previous']:
        raise StepError('rollback_incomplete',
                        f'Gateway undo finished but edge.health reported {after_version} instead of '
                        f'{parsed["expected_previous"]}.',
                        definite=False)
    native = dict(before_version=parsed['version'], version=after_version,
                  tag=parsed['tag'], commit=parsed['commit'])
    return dict(verdict=f'Gateway rolled back from {parsed["version"]} to {after_version}.',
                native=native, data=dict(native, health=after_health))


# ---------- Step 1 uncredentialed verify unit + launcher ----------

VERIFY_UNIT_TIMEOUT = 240
REMOTE_RELEASES_DIR = '/var/lib/ce-edge/releases'
REMOTE_STATE_DIR = '/var/lib/ce-edge/release-state'


def verify_release_argv(tag: str, commit: str, archive_sha256: str, *, as_root=True, unit=None) -> list[str]:
    """Uncredentialed transient unit (DynamicUser, no SSH keys, no gateway IP) that downloads and verifies a release."""
    import om_admin as adm
    unit = unit or 'om-edge-verify-' + uuid.uuid4().hex[:12] + '.service'
    props = [
        'DynamicUser=yes', 'NoNewPrivileges=yes', 'ProtectSystem=strict', 'ProtectHome=yes',
        'PrivateTmp=yes', 'PrivateDevices=yes', 'PrivateIPC=yes', 'ProtectProc=invisible',
        'ProcSubset=pid', 'ProtectKernelTunables=yes', 'ProtectKernelModules=yes',
        'ProtectKernelLogs=yes', 'ProtectControlGroups=yes', 'ProtectClock=yes',
        'ProtectHostname=yes', 'RestrictNamespaces=yes', 'RestrictRealtime=yes',
        'RestrictSUIDSGID=yes', 'LockPersonality=yes', 'MemoryDenyWriteExecute=yes',
        'CapabilityBoundingSet=', 'AmbientCapabilities=', 'SystemCallFilter=@system-service',
        'SystemCallArchitectures=native', 'RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6',
        'LimitCORE=0', 'UMask=0077', 'MemoryMax=256M', 'TasksMax=32',
        f'RuntimeMaxSec={VERIFY_UNIT_TIMEOUT}',
        'Environment=PATH=/usr/bin', 'Environment=LANG=C.UTF-8',
        'IPAddressAllow=127.0.0.53',
        'IPAddressDeny=' + ' '.join(adm.LOCAL_NETWORKS),
    ]
    lib_dir = os.path.dirname(os.path.abspath(__file__))
    boot = (f'import sys; sys.path.insert(0, {lib_dir!r}); '
            'import om_admin_fam_edge; raise SystemExit(om_admin_fam_edge.verify_release_cli(sys.argv[1:]))')
    cmd = ['/usr/bin/python3', '-I', '-B', '-c', boot, tag, commit, archive_sha256]
    if not as_root:
        return cmd
    argv = ['/usr/bin/systemd-run', '--pipe', '--wait', '--collect', '--quiet', '--unit=' + unit]
    for prop in props:
        argv.append('--property=' + prop)
    return argv + ['--'] + cmd


def _stop_launch(admin, op_id, code, message):
    def mark(o):
        o['state'] = 'failed'
        o['verdict'] = code + ': ' + message
        o['settled_at'] = c.iso_now().isoformat()
    op = admin.store.update(op_id, mark)
    return {'op': admin.view(op), 'run': 'stopped', 'error': message}


def launch_edge_release(admin, op, cap):
    """LAUNCH for edge.release.install: verify archive in uncredentialed Step 1, stage it, then start Step 2."""
    import om_admin as adm
    import om_admin_credential as cred
    import om_admin_store as st
    args = op['args']
    try:
        parsed = check_release_args(args)
    except Refused as error:
        return _stop_launch(admin, op['id'], error.code, str(error))
    argv = verify_release_argv(parsed['tag'], parsed['commit'], parsed['archive_sha256'])
    try:
        rc, out, err = admin.runner(argv, timeout=VERIFY_UNIT_TIMEOUT + 60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return _stop_launch(admin, op['id'], 'verify_failed', f'Verification unit failed ({type(exc).__name__}).')
    if rc != 0:
        detail = (err.decode('utf-8', 'replace').strip().splitlines() or ['verification failed'])[-1][:200]
        return _stop_launch(admin, op['id'], 'verify_failed', detail)
    if not out or len(out) > cred.MAX_STAGED:
        return _stop_launch(admin, op['id'], 'archive_too_large',
                            f'Verified archive size ({len(out)} bytes) exceeds staging limit.')
    if hashlib.sha256(out).hexdigest() != parsed['archive_sha256']:
        return _stop_launch(admin, op['id'], 'checksum', 'Verified archive SHA-256 mismatch before staging.')
    try:
        verify_edge_archive(out, parsed['version'], parsed['commit'])
    except Refused as error:
        return _stop_launch(admin, op['id'], error.code, str(error))
    current = admin.store.read(op['id'])
    if current.get('state') == 'cancel-requested':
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


# ---------- Step 2 gateway-only SSH transport (fixed install & undo actions only) ----------

def _remote_release_id(version: str, commit: str) -> str:
    return f'{version}-{commit[:12]}'


def _remote_unit_name(version: str, commit: str) -> str:
    return f'ce-edge-release-{version}-{commit[:12]}.service'


_REMOTE_PREFLIGHT_SCRIPT = r"""
import fcntl, json, os, pathlib, subprocess, sys
rel_id = sys.argv[1]
unit = sys.argv[2]
releases_root = pathlib.Path(os.environ.get('OM_EDGE_RELEASES_ROOT', '/var/lib/ce-edge/releases'))
state_dir = pathlib.Path(os.environ.get('OM_EDGE_STATE_DIR', '/var/lib/ce-edge/release-state'))
config_dir = pathlib.Path(os.environ.get('OM_EDGE_CONFIG_DIR', '/etc/ce-edge'))
route_lock = pathlib.Path(os.environ.get('OM_EDGE_ROUTE_LOCK', '/run/ce-edge.lock'))
systemctl = os.environ.get('OM_EDGE_SYSTEMCTL', 'systemctl')

def is_active(unit_name):
    return subprocess.run([systemctl, 'is-active', '--quiet', unit_name],
                          stdin=subprocess.DEVNULL, capture_output=True).returncode == 0

def lock_busy(lock_path):
    if not lock_path.exists():
        return False
    fd = os.open(lock_path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        except BlockingIOError:
            return True
    finally:
        os.close(fd)

# Scan all release folders first so a restart on any target is always reported as interrupted.
if releases_root.is_dir():
    for entry in sorted(releases_root.iterdir()):
        sf = entry / 'status.json'
        if not sf.is_file():
            continue
        try:
            st = json.loads(sf.read_text('utf-8'))
        except (OSError, ValueError):
            continue
        if st.get('state') == 'running' and not is_active(f'ce-edge-release-{entry.name}.service'):
            st['state'] = 'interrupted'
            print(json.dumps({'state': 'interrupted', 'status': st}))
            sys.exit(0)

base = releases_root / rel_id
status_file = base / 'status.json'
if base.exists():
    status = {}
    if status_file.is_file():
        try:
            status = json.loads(status_file.read_text('utf-8'))
        except (OSError, ValueError):
            status = {}
    if status.get('state') == 'running' and not is_active(unit):
        status['state'] = 'interrupted'
        print(json.dumps({'state': 'interrupted', 'status': status}))
        sys.exit(0)
    print(json.dumps({'state': 'exists', 'status': status}))
    sys.exit(0)

if (state_dir / 'pending.json').exists() or (state_dir.parent / 'rollback.json').exists():
    print(json.dumps({'state': 'busy', 'message': 'Another gateway release or route recovery is pending.'}))
    sys.exit(0)
if lock_busy(route_lock):
    print(json.dumps({'state': 'busy', 'message': 'Gateway route lock is held.'}))
    sys.exit(0)
paths_file = config_dir / 'paths.json'
if paths_file.is_file():
    try:
        tls_lock = json.loads(paths_file.read_text('utf-8')).get('tls_lock')
    except (OSError, ValueError):
        tls_lock = None
    if isinstance(tls_lock, str) and tls_lock and lock_busy(pathlib.Path(tls_lock)):
        print(json.dumps({'state': 'busy', 'message': 'Gateway TLS lock is held.'}))
        sys.exit(0)
if is_active('gateway-wildcard.service'):
    print(json.dumps({'state': 'busy', 'message': 'Gateway certificate signing is active.'}))
    sys.exit(0)
print(json.dumps({'state': 'ready'}))
"""

_REMOTE_STATUS_SCRIPT = r"""
import json, os, pathlib, subprocess, sys
rel_id, unit = sys.argv[1], sys.argv[2]
releases_root = pathlib.Path(os.environ.get('OM_EDGE_RELEASES_ROOT', '/var/lib/ce-edge/releases'))
systemctl = os.environ.get('OM_EDGE_SYSTEMCTL', 'systemctl')
status_file = releases_root / rel_id / 'status.json'
if not status_file.is_file():
    print(json.dumps({'state': 'missing'}))
    sys.exit(0)
try:
    status = json.loads(status_file.read_text('utf-8'))
except (OSError, ValueError):
    print(json.dumps({'state': 'unreadable'}))
    sys.exit(0)
active = subprocess.run([systemctl, 'is-active', '--quiet', unit],
                        stdin=subprocess.DEVNULL, capture_output=True).returncode == 0
if status.get('state') == 'running' and not active:
    status['state'] = 'interrupted'
print(json.dumps(status))
"""

_REMOTE_DETACHED_RUNNER = r"""
import json, os, pathlib, subprocess, sys
base = pathlib.Path(sys.argv[1])
pkg = pathlib.Path(sys.argv[2])
before_ver, target_ver, test_host, test_target = sys.argv[3:7]
state_dir = pathlib.Path(os.environ.get('OM_EDGE_STATE_DIR', '/var/lib/ce-edge/release-state'))
status_file = base / 'status.json'
pending_file = state_dir / 'pending.json'
python_bin = os.environ.get('OM_EDGE_PYTHON', '/usr/bin/python3')

def write_status(state, stage, changed, after_ver=None, error_code=None):
    tmp = base / '.status.json.tmp'
    doc = {'schema': 1, 'state': state, 'stage': stage, 'changed': changed,
           'before_version': before_ver, 'target_version': target_ver,
           'after_version': after_ver, 'error_code': error_code}
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        json.dump(doc, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, status_file)

def run_script(script, *args):
    try:
        done = subprocess.run([python_bin, '-I', str(pkg / script), *args],
                              cwd=str(pkg), stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=300, env={'PATH': '/usr/bin:/usr/sbin', 'LANG': 'C.UTF-8'})
        return done.returncode, done.stdout.decode('utf-8', 'replace'), done.stderr.decode('utf-8', 'replace')
    except subprocess.TimeoutExpired:
        return 124, '', 'timeout'
    except OSError:
        return 127, '', 'exec_error'

def do_undo(stage_code):
    last_ver = None
    try:
        for _ in range(2):
            rc, out, _ = run_script('scripts/undo.py')
            for line in out.splitlines():
                if line.startswith('After undo:'):
                    last_ver = line.split(':', 1)[1].strip()
            if rc == 0 and last_ver == before_ver:
                write_status('rolled_back', stage_code, True, after_ver=before_ver, error_code=stage_code)
                return
    except BaseException:
        pass
    write_status('undo_failed', stage_code, True, after_ver=last_ver, error_code='undo_failed')

changed = False
try:
    write_status('running', 'install', False)
    rc_inst, out_inst, err_inst = run_script('scripts/install.py')
    if rc_inst != 0:
        combined = (out_inst + '\n' + err_inst).lower()
        if not pending_file.exists() and ('busy' in combined or 'lock' in combined or 'pending' in combined):
            write_status('busy', 'install', False, after_ver=before_ver, error_code='busy')
            sys.exit(0)
        if pending_file.exists():
            changed = True
            do_undo('install_failed')
        else:
            write_status('failed', 'install', False, after_ver=before_ver, error_code='install_failed')
        sys.exit(0)

    changed = True
    write_status('running', 'check', True)
    rc_chk, _, _ = run_script('scripts/check.py')
    if rc_chk != 0:
        do_undo('check_failed')
        sys.exit(0)

    write_status('running', 'switch-on', True)
    rc_sw, _, _ = run_script('scripts/switch-on.py', test_host, test_target)
    if rc_sw != 0:
        do_undo('switch_on_failed')
        sys.exit(0)

    write_status('succeeded', 'done', True, after_ver=target_ver)
except SystemExit:
    raise
except BaseException:
    if changed:
        do_undo('runner_error')
    else:
        write_status('failed', 'runner', False, after_ver=before_ver, error_code='runner_error')
"""

_REMOTE_INSTALL_BOOTSTRAP = r"""
import hashlib, json, os, pathlib, subprocess, sys, tarfile, time
rel_id, unit, version, commit, expected_sha, before_ver, test_host, test_target = sys.argv[1:9]
releases_root = pathlib.Path(os.environ.get('OM_EDGE_RELEASES_ROOT', '/var/lib/ce-edge/releases'))
systemctl = os.environ.get('OM_EDGE_SYSTEMCTL', 'systemctl')
releases_root.mkdir(mode=0o700, parents=True, exist_ok=True)
base = releases_root / rel_id
try:
    os.mkdir(base, 0o700)
except FileExistsError:
    print(json.dumps({'state': 'exists'}))
    sys.exit(0)
data = sys.stdin.buffer.read()
if hashlib.sha256(data).hexdigest() != expected_sha:
    print(json.dumps({'state': 'failed', 'stage': 'copy', 'changed': False, 'error_code': 'checksum_mismatch'}))
    sys.exit(0)
archive = base / f'ce-edge-{version}.tar.gz'
fd = os.open(archive, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
with os.fdopen(fd, 'wb') as f:
    f.write(data)
    f.flush()
    os.fsync(f.fileno())
with tarfile.open(archive, 'r:gz') as tar:
    tar.extractall(base, filter='data')
pkg = base / f'ce-edge-{version}'
if (not (pkg / 'VERSION').is_file() or (pkg / 'VERSION').read_text('utf-8').strip() != version
        or not (pkg / 'COMMIT').is_file() or (pkg / 'COMMIT').read_text('utf-8').strip() != commit):
    print(json.dumps({'state': 'failed', 'stage': 'verify', 'changed': False, 'error_code': 'identity_mismatch'}))
    sys.exit(0)
if subprocess.run(['sha256sum', '--check', '--strict', 'SHA256SUMS'], cwd=str(pkg),
                  stdin=subprocess.DEVNULL, capture_output=True).returncode != 0:
    print(json.dumps({'state': 'failed', 'stage': 'verify', 'changed': False, 'error_code': 'checksum_mismatch'}))
    sys.exit(0)
runner_path = base / 'runner.py'
rfd = os.open(runner_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
with os.fdopen(rfd, 'w', encoding='utf-8') as f:
    f.write(os.environ['OM_EDGE_RUNNER'])
    f.flush()
    os.fsync(f.fileno())
start = subprocess.run(['systemd-run', '--unit=' + unit, '--collect', '--no-block', '--',
                        '/usr/bin/python3', '-I', str(runner_path), str(base), str(pkg),
                        before_ver, version, test_host, test_target],
                       stdin=subprocess.DEVNULL, capture_output=True, text=True)
if start.returncode != 0:
    print(json.dumps({'state': 'failed', 'stage': 'launch', 'changed': False, 'error_code': 'unit_launch_failed'}))
    sys.exit(0)
status_file = base / 'status.json'
deadline = time.monotonic() + 600
while time.monotonic() < deadline:
    active = subprocess.run([systemctl, 'is-active', '--quiet', unit],
                            stdin=subprocess.DEVNULL, capture_output=True).returncode == 0
    if status_file.is_file():
        try:
            doc = json.loads(status_file.read_text('utf-8'))
        except (OSError, ValueError):
            doc = {}
        if doc.get('state') in ('succeeded', 'rolled_back', 'busy', 'failed', 'undo_failed'):
            print(json.dumps(doc))
            sys.exit(0)
        if not active:
            doc['state'] = 'interrupted'
            print(json.dumps(doc))
            sys.exit(0)
    elif not active:
        print(json.dumps({'state': 'interrupted'}))
        sys.exit(0)
    time.sleep(0.5)
print(json.dumps({'state': 'running'}))
"""

_REMOTE_UNDO_SCRIPT = r"""
import json, os, pathlib, subprocess, sys
rel_id, version, commit, expected_prev, unit = sys.argv[1:6]
releases_root = pathlib.Path(os.environ.get('OM_EDGE_RELEASES_ROOT', '/var/lib/ce-edge/releases'))
state_dir = pathlib.Path(os.environ.get('OM_EDGE_STATE_DIR', '/var/lib/ce-edge/release-state'))
systemctl = os.environ.get('OM_EDGE_SYSTEMCTL', 'systemctl')
python_bin = os.environ.get('OM_EDGE_PYTHON', '/usr/bin/python3')
base = releases_root / rel_id
pkg = base / f'ce-edge-{version}'

if subprocess.run([systemctl, 'is-active', '--quiet', unit],
                  stdin=subprocess.DEVNULL, capture_output=True).returncode == 0:
    print(json.dumps({'ok': False, 'code': 'busy'}))
    sys.exit(0)

if not (pkg / 'scripts/undo.py').is_file():
    print(json.dumps({'ok': False, 'code': 'missing_package'}))
    sys.exit(0)

if (not (pkg / 'VERSION').is_file() or (pkg / 'VERSION').read_text('utf-8').strip() != version
        or not (pkg / 'COMMIT').is_file() or (pkg / 'COMMIT').read_text('utf-8').strip() != commit):
    print(json.dumps({'ok': False, 'code': 'identity_mismatch'}))
    sys.exit(0)

if subprocess.run(['sha256sum', '--check', '--strict', 'SHA256SUMS'], cwd=str(pkg),
                  stdin=subprocess.DEVNULL, capture_output=True).returncode != 0:
    print(json.dumps({'ok': False, 'code': 'identity_mismatch'}))
    sys.exit(0)

receipt_path = state_dir / 'pending.json' if (state_dir / 'pending.json').is_file() else state_dir / 'verified.json'
if not receipt_path.is_file():
    print(json.dumps({'ok': False, 'code': 'missing_package'}))
    sys.exit(0)
try:
    receipt = json.loads(receipt_path.read_text('utf-8'))
except (OSError, ValueError):
    print(json.dumps({'ok': False, 'code': 'missing_package'}))
    sys.exit(0)

if receipt.get('id') != [version, commit]:
    print(json.dumps({'ok': False, 'code': 'identity_mismatch'}))
    sys.exit(0)

if 'before' in receipt:
    before_files = (receipt.get('before') or {}).get('files') or {}
    before_ver_entry = before_files.get('VERSION')
    saved_prev = before_ver_entry[1].strip() if isinstance(before_ver_entry, list) and len(before_ver_entry) == 2 and isinstance(before_ver_entry[1], str) else None
    if saved_prev != expected_prev:
        print(json.dumps({'ok': False, 'code': 'predecessor_mismatch'}))
        sys.exit(0)

res = subprocess.run([python_bin, '-I', str(pkg / 'scripts/undo.py')],
                     cwd=str(pkg), stdin=subprocess.DEVNULL, capture_output=True, timeout=300,
                     env={'PATH': '/usr/bin:/usr/sbin', 'LANG': 'C.UTF-8'})
stdout_text = res.stdout.decode('utf-8', 'replace')
restored = None
for line in stdout_text.splitlines():
    if line.startswith('After undo:'):
        restored = line.split(':', 1)[1].strip()
ok = res.returncode == 0 and restored == expected_prev
if ok and base.is_dir():
    tmp = base / '.status.json.tmp'
    doc = {'schema': 1, 'state': 'rolled_back', 'stage': 'undo', 'changed': True,
           'before_version': expected_prev, 'target_version': version, 'after_version': restored, 'error_code': None}
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        json.dump(doc, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, base / 'status.json')
print(json.dumps({'ok': ok, 'version': restored}))
"""


class SshReleaseTransport:
    """Fixed install/undo transport over pinned Session SSH (sudo -n only) + gateway-key edge.health."""

    def __init__(self, edge_target: dict, release_target: dict, gateway_key: bytes, owner_key: bytes, *, run=None):
        self.edge_target = edge_target
        self.release_target = release_target
        self.gateway_key = gateway_key
        self.owner_key = owner_key
        self._run = run

    def _ssh_sudo_python(self, script: str, script_args: list[str], *, stdin_bytes: bytes = b'',
                         extra_env: dict[str, str] | None = None, timeout: int = 120) -> dict:
        import shlex
        with Session(self.release_target, self.owner_key) as ssh:
            env_prefix = ''
            if extra_env:
                env_prefix = ' '.join(f'{k}={shlex.quote(v)}' for k, v in extra_env.items()) + ' '
            remote_cmd = (f'sudo -n -- /usr/bin/env {env_prefix}/usr/bin/python3 -I -c '
                          f'{shlex.quote(script)} ' + ' '.join(shlex.quote(a) for a in script_args))
            argv = ssh.argv() + [remote_cmd]
            runner = self._run or (lambda a, inp, env, to: subprocess.run(
                a, input=inp, capture_output=True, timeout=to, env=env))
            done = runner(argv, stdin_bytes, dict(ENV), timeout)
        if done.returncode != 0:
            stderr_low = (done.stderr or b'').decode('utf-8', 'replace').lower()
            if 'password is required' in stderr_low or 'a password is required' in stderr_low:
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

    def preflight(self, version: str, commit: str) -> dict:
        rel_id = _remote_release_id(version, commit)
        unit = _remote_unit_name(version, commit)
        return self._ssh_sudo_python(_REMOTE_PREFLIGHT_SCRIPT, [rel_id, unit], timeout=30)

    def install_release(self, release: dict, test_hostname: str, test_target: str, before_version: str) -> dict:
        rel_id = _remote_release_id(release['version'], release['commit'])
        unit = _remote_unit_name(release['version'], release['commit'])
        return self._ssh_sudo_python(
            _REMOTE_INSTALL_BOOTSTRAP,
            [rel_id, unit, release['version'], release['commit'],
             release['archive_sha256'], before_version, test_hostname, test_target],
            stdin_bytes=release['archive_bytes'],
            extra_env={'OM_EDGE_RUNNER': _REMOTE_DETACHED_RUNNER},
            timeout=660,
        )

    def read_status(self, version: str, commit: str) -> dict:
        rel_id = _remote_release_id(version, commit)
        unit = _remote_unit_name(version, commit)
        return self._ssh_sudo_python(_REMOTE_STATUS_SCRIPT, [rel_id, unit], timeout=30)

    def undo_release(self, version: str, commit: str, before_version: str) -> dict:
        rel_id = _remote_release_id(version, commit)
        unit = _remote_unit_name(version, commit)
        return self._ssh_sudo_python(_REMOTE_UNDO_SCRIPT, [rel_id, version, commit, before_version, unit], timeout=360)


def readback_edge_release(op: dict, *, credential=None, transport=None) -> str | None:
    """Read-only reconciliation for an unknown edge.release.install or edge.release.undo operation."""
    cap_id = op.get('capability')
    facts = (op.get('plan') or {}).get('facts') or {}
    if cap_id not in RELEASE_ROWS or not isinstance(facts, dict):
        return None
    version = facts.get('version')
    commit = facts.get('commit')
    if not isinstance(version, str) or not isinstance(commit, str):
        return None
    if transport is None:
        if credential is None:
            return None
        try:
            owner_key = credential(OWNER_CREDENTIAL)
            gateway_key = credential(CREDENTIAL)
        except Exception:
            return None
        edge_target = facts.get('edge')
        rel_target = facts.get('edge_release')
        if not isinstance(edge_target, dict) or not isinstance(rel_target, dict):
            return None
        transport = SshReleaseTransport(edge_target, rel_target, gateway_key, owner_key)
    try:
        st_doc = transport.read_status(version, commit)
        health = transport.probe_health()
    except (OSError, TimeoutError, subprocess.TimeoutExpired, ValueError, Refused):
        return None
    if not isinstance(st_doc, dict) or not isinstance(health, dict):
        return None
    state = st_doc.get('state')
    live_ver = health.get('version')
    if cap_id == 'edge.release.install':
        if state == 'succeeded' and live_ver == version:
            return 'succeeded'
        if state in ('rolled_back', 'busy', 'interrupted', 'failed', 'undo_failed'):
            return 'failed'
        return None
    expected_prev = facts.get('expected_previous')
    if state == 'rolled_back' and live_ver == expected_prev:
        return 'succeeded'
    if state in ('failed', 'undo_failed', 'interrupted'):
        return 'failed'
    return None


def edge_release_step(step, owner_key, *, open_=None, read_credential=None, transport=None):
    """Step 2 executor for edge.release.install (gateway-only om-govx unit)."""
    from om_admin_exec import credential as _read_cred
    reader = read_credential or _read_cred
    facts = step.get('facts')
    try:
        expected = facts_for('edge.release.install', step.get('args'),
                             facts.get('edge') if isinstance(facts, dict) else None,
                             {'user': facts['edge_release']['user']} if isinstance(facts, dict) and isinstance(facts.get('edge_release'), dict) and 'user' in facts['edge_release'] else None)
        if not isinstance(facts, dict) or facts != expected:
            raise Refused('plan', 'Unbound gateway release step.')
    except (Refused, ValueError) as error:
        raise StepError('plan', str(error), definite=True) from None
    gateway_key = reader(CREDENTIAL)
    staged_bytes = reader('edge-archive')
    tx = transport or SshReleaseTransport(facts['edge'], facts['edge_release'], gateway_key, owner_key)
    return run_edge_release_install(
        step['args'], tx,
        verified_release={'archive_bytes': staged_bytes},
    )


def edge_release_undo_step(step, owner_key, *, open_=None, read_credential=None, transport=None):
    """Executor for edge.release.undo (gateway-only om-govx unit)."""
    from om_admin_exec import credential as _read_cred
    reader = read_credential or _read_cred
    facts = step.get('facts')
    try:
        expected = facts_for('edge.release.undo', step.get('args'),
                             facts.get('edge') if isinstance(facts, dict) else None,
                             {'user': facts['edge_release']['user']} if isinstance(facts, dict) and isinstance(facts.get('edge_release'), dict) and 'user' in facts['edge_release'] else None)
        if not isinstance(facts, dict) or facts != expected:
            raise Refused('plan', 'Unbound gateway undo step.')
    except (Refused, ValueError) as error:
        raise StepError('plan', str(error), definite=True) from None
    gateway_key = reader(CREDENTIAL)
    tx = transport or SshReleaseTransport(facts['edge'], facts['edge_release'], gateway_key, owner_key)
    return run_edge_release_undo(step['args'], tx)


STEPS = {
    **{cap_id: (edge_step, CREDENTIAL) for cap_id in RESTRICTED_ROWS},
    'edge.release.install': (edge_release_step, OWNER_CREDENTIAL),
    'edge.release.undo': (edge_release_undo_step, OWNER_CREDENTIAL),
}
PLANNERS = {cap_id: _planner(cap_id) for cap_id in ROWS}
NETWORK = {cap_id: allowed_address for cap_id in ROWS}
LAUNCH = {'edge.release.install': launch_edge_release}
FRONT = {}
READBACK = {
    'edge.preview.remove': unknown_until_observed,
    'edge.release.install': readback_edge_release,
    'edge.release.undo': readback_edge_release,
}


def verify_release_cli(argv: list[str]) -> int:
    """Entrypoint for the isolated Step 1 verification unit."""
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
