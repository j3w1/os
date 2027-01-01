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
import tarfile
import tempfile
import time

import om_core as c
from om_admin_exec import StepError
from om_admin_families import PlanError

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


STEPS = {cap_id: (edge_step, CREDENTIAL) for cap_id in ROWS}
PLANNERS = {cap_id: _planner(cap_id) for cap_id in ROWS}
NETWORK = {cap_id: allowed_address for cap_id in ROWS}
LAUNCH = {}
FRONT = {}
READBACK = {'edge.preview.remove': unknown_until_observed}


# ---------- ce-edge release verification and orchestration (access-free core) ----------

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
    if not isinstance(args, dict) or set(args) != {'tag', 'commit', 'test_hostname', 'test_target'}:
        raise Refused('format', 'Gateway release install requires exactly tag, commit, test_hostname and test_target.')
    tag = args['tag']
    if not isinstance(tag, str) or not EDGE_RELEASE_TAG.fullmatch(tag):
        raise Refused('format', 'tag must be a full release tag like v0.1.4.')
    version = tag[1:]
    if parse_edge_version(version) < MIN_EDGE_VERSION:
        raise Refused('version', 'Gateway release target must be 0.1.2 or newer.')
    commit = args['commit']
    if not isinstance(commit, str) or not SHA1_HEX.fullmatch(commit):
        raise Refused('format', 'commit must be a full 40-character lowercase hex SHA.')
    try:
        test_hostname = c.preview_hostname(args['test_hostname'])
    except (TypeError, ValueError):
        raise Refused('format', 'test_hostname must be a valid preview hostname.') from None
    test_target = check_test_target(args['test_target'], allowed_addresses=allowed_addresses)
    return dict(tag=tag, version=version, commit=commit, test_hostname=test_hostname, test_target=test_target)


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


def _gh_verify_attestation(archive_path: str, commit: str, *, tmp_dir: str) -> list:
    argv = [GH, 'attestation', 'verify', archive_path, '--hostname', 'github.com',
            '--repo', EDGE_RELEASE_REPO, '--signer-workflow', EDGE_RELEASE_WORKFLOW,
            '--source-ref', EDGE_RELEASE_SOURCE_REF, '--source-digest', commit,
            '--deny-self-hosted-runners', '--format', 'json']
    env = dict(ENV, HOME=tmp_dir, XDG_CACHE_HOME=tmp_dir)
    try:
        done = subprocess.run(argv, input=b'', capture_output=True, timeout=120, env=env)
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


def fetch_and_verify_edge_release(tag: str, commit: str, *, fetch_bytes=None,
                                  verify_attestation=None, tmp_dir=None) -> dict:
    """Download one j3w1/ce-edge release and verify its SHA-256, GitHub provenance and archive contents."""
    if not isinstance(tag, str) or not EDGE_RELEASE_TAG.fullmatch(tag):
        raise Refused('format', 'tag must be a full release tag like v0.1.4.')
    version = tag[1:]
    if parse_edge_version(version) < MIN_EDGE_VERSION:
        raise Refused('version', 'Gateway release target must be 0.1.2 or newer.')
    if not isinstance(commit, str) or not SHA1_HEX.fullmatch(commit):
        raise Refused('format', 'commit must be a full 40-character lowercase hex SHA.')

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
    expected_sha256 = digest_match.group(1)
    body = release.get('body')
    if isinstance(body, str):
        body_match = BODY_DIGEST.search(body)
        if body_match and body_match.group(1) != expected_sha256:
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
    if hashlib.sha256(data).hexdigest() != expected_sha256:
        raise Refused('checksum', 'Release archive SHA-256 mismatch. Nothing copied to the gateway.')

    folder = tempfile.mkdtemp(prefix='ce-edge-release-', dir=tmp_dir or TMP)
    archive_path = os.path.join(folder, archive_name)
    try:
        _write_private(archive_path, data)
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


def run_edge_release_install(args: dict, transport, *, allowed_addresses=None,
                             fetch_bytes=None, verify_attestation=None,
                             tmp_dir=None, dispatch=None) -> dict:
    """Verify a j3w1/ce-edge release locally, install it through transport, undo on failure, and verify version."""
    try:
        parsed = check_release_args(args, allowed_addresses=allowed_addresses)
        release = fetch_and_verify_edge_release(
            parsed['tag'], parsed['commit'],
            fetch_bytes=fetch_bytes, verify_attestation=verify_attestation, tmp_dir=tmp_dir,
        )
    except Refused as error:
        raise StepError(error.code, str(error), definite=True) from None

    before_version, _ = _probe_version(transport)
    try:
        check_edge_upgrade(before_version, release['version'])
    except Refused as error:
        raise StepError(error.code, str(error), definite=True) from None

    try:
        pre = transport.preflight(release['version'], release['commit'])
    except (OSError, TimeoutError, ValueError) as exc:
        raise StepError('gateway', f'Gateway preflight failed before copy: {exc}', definite=True) from None
    except Refused as error:
        raise StepError(error.code, str(error), definite=True) from None

    if not isinstance(pre, dict) or pre.get('state') != 'ready':
        state = pre.get('state') if isinstance(pre, dict) else 'preflight'
        msg = (pre.get('message') if isinstance(pre, dict) else None) or f'Gateway preflight refused ({state}).'
        raise StepError(state or 'preflight', msg, definite=True, data=pre if isinstance(pre, dict) else None)

    if dispatch is None:
        from om_admin_exec import dispatch as _dispatch
        dispatch = _dispatch
    dispatch('edge.release.install')

    try:
        outcome = transport.install_release(release, parsed['test_hostname'], parsed['test_target'], before_version)
    except (OSError, TimeoutError, ValueError):
        # Connection broke mid-flight: read back the self-completing remote runner's state if reachable.
        try:
            outcome = transport.read_status(release['version'], release['commit'])
        except (OSError, TimeoutError, ValueError):
            outcome = None
        if not isinstance(outcome, dict) or outcome.get('state') not in ('succeeded', 'rolled_back', 'busy', 'failed', 'undo_failed'):
            raise StepError('gateway',
                            'Connection lost during gateway release install; remote state is unknown. '
                            'Inspect remote status and edge.health before retrying.',
                            definite=False) from None

    if not isinstance(outcome, dict):
        raise StepError('gateway', 'Unreadable gateway install outcome.', definite=False)

    state = outcome.get('state')
    changed = outcome.get('changed', True)
    cause = outcome.get('message') or f'Gateway install failed at {outcome.get("stage") or "unknown"}.'

    if state == 'busy' and changed is False:
        raise StepError('busy', outcome.get('message') or 'Gateway is busy; nothing changed.', definite=True)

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

    _undo_and_verify(transport, release, before_version, cause=cause)
