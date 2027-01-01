"""Transactional updates of the OM-managed Orca server; never called at import time.

Network discovery is separate from the reviewed rebuild pin. Only an owner admin
session may apply; the running Orca cgroup must never update itself.
"""
from __future__ import annotations

import contextlib
from concurrent.futures import Future
from contextvars import ContextVar
import datetime
import hashlib
from http.client import HTTPSConnection, HTTPResponse
import json
import os
import pathlib
import re
import shutil
import socket
import ssl
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from urllib.error import HTTPError
from urllib.parse import urlsplit
import uuid

from om_core import (DEV_HOST, HOME, LOCKS, LockBusy, ORCA_ROOT, ORCA_RUNTIME_ID, VAR, atomic, as_owner, boot_id, capture,
                     fsync_directory, lock, require_host, uidgid, update_bytes, update_progress)
from omctl.style import echo
from om_manage import confirm

ROOT = ORCA_ROOT
STATE = VAR / 'orca-update'
PUBLIC_STATE = VAR / 'orca-update-status.json'
#: Written by the update controller just before it starts Orca inside a transaction. The start
#: guard runs in orca-serve's own PID namespace (PrivatePIDs=yes) and cannot see the controller,
#: so this root-owned, short-lived record is what proves the start is the controller's own.
START_AUTHORIZATION = VAR / 'orca-start-authorization.json'
START_WINDOW = 30
STAGING = HOME / '.local/state/om/installers/orca-update'
LOCK = LOCKS['orca']
API = 'https://api.github.com/repos/stablyai/orca/releases/latest'
VENDOR = 'https://downloads.orca.dev/latest/orca-linux.AppImage'
MAX_IMAGE_BYTES = 2 * 1024**3
IMAGE_STALL_SECONDS = 60
IMAGE_DEADLINE_SECONDS = 300
MAX_ASAR_BYTES = 64 * 1024**2
VERSION = re.compile(r'v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\Z')
TERMINAL = {'accepted', 'rolled-back', 'not-stopped'}
#: Pre-stop drain-gate StepError codes raised before any native stop begins.
_DRAIN_PRE_STOP_CODES = frozenset({
    'drain_census_unreliable',
    'drain_sessions_changed',
    'drain_card',
    'drain_window',
})
#: On a DRAINED stop port, durable authority revocations raised before native stop also settle cleanly.
_DRAIN_AUTHORITY_PRE_STOP_CODES = _DRAIN_PRE_STOP_CODES | frozenset({
    'stage_d_hold',
    'stopped',
    'cancelled',
    'epoch',
    'state',
    'store',
    'caller_binding',
})
#: Non-terminal phases that can still represent a transaction whose stop never happened.
#: A bare 'stopping' journal stays ambiguous (crash or cancelled stop) and never settles as no-stop.
_NO_STOP_PHASES = frozenset({'update-failed', 'rollback-failed'})
_MANAGEMENT_DEPTH = 0
_UPDATING = False
_GOVERNED_VENDOR = ContextVar('governed_orca_vendor', default=None)
#: Tracks native stop attempts independently of WaitBudget/pre_stop_budget().
_STOP_ATTEMPT = ContextVar('orca_update_stop_attempt', default=None)


_native_atomic = atomic


def atomic(path, *args, **kwargs):
    # Protected journals/public receipts are factual evidence. Release/start
    # authorization files additionally require the active finite effect scope.
    path=pathlib.Path(path)
    factual=path==PUBLIC_STATE or path.parent==STATE
    _effect_check(mutating=not factual)
    return _native_atomic(path,*args,**kwargs)


def _effect_check(*, mutating=False):
    from om_orca_maintenance import pre_stop_budget
    import om_orca_window
    budget = pre_stop_budget()
    if budget is not None:
        budget.checkpoint()
    om_orca_window.lifecycle_check(mutating=mutating)
    if budget is not None:
        budget.remaining()


def _effect(name):
    import om_orca_window
    return om_orca_window.lifecycle_effect(name)


def _probe_capture(args, timeout=20):
    from om_orca_maintenance import pre_stop_budget
    budget = pre_stop_budget()
    rc, output = capture(args, timeout=min(timeout, budget.remaining()) if budget is not None else timeout)
    if budget is not None:
        budget.remaining()
    return rc, output


def _recovery_running_detail() -> str | None:
    """Return a plain description when seat recovery is actively running, else None."""
    import om_admin_store as st
    import om_orca_restart as restart

    try:
        row = st.Store().state().get('orca_start')
    except (OSError, ValueError, st.StoreError):
        return None
    if not isinstance(row, dict) or row.get('boot_id') != boot_id():
        return None
    if not (row.get('running') is True or row.get('status') == 'running'):
        return None
    at = row.get('at')
    if not isinstance(at, (int, float)) or time.time() - at > restart.BUDGET_S:
        return None
    try_num = row.get('pass') or 1
    return f'{restart.UNIT}: recovery running (try {try_num}/{restart.TRIES})'


@contextlib.contextmanager
def management(*, timeout=None):
    # One process can reconcile while already holding the lifecycle lock.
    global _MANAGEMENT_DEPTH
    if _MANAGEMENT_DEPTH:
        yield
        return
    # A pre-upgrade worker archive loads this module after the install and still
    # calls management() without a timeout for capability readback.
    if timeout is None and sys.argv[1:3] == ['run', 'install'] and os.geteuid() == 0:
        from om_release_jobs import is_install_worker, management_lock

        if is_install_worker(sys.argv):
            with management_lock():
                yield
            return
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(lock(LOCK) if timeout is None else lock(LOCK, timeout=timeout))
        except LockBusy:
            detail = _recovery_running_detail()
            if detail:
                raise LockBusy(
                    f'Seat recovery is still running ({detail}); wait for it to finish before running an update.'
                ) from None
            raise
        _MANAGEMENT_DEPTH += 1
        try:
            yield
        finally:
            _MANAGEMENT_DEPTH -= 1


@contextlib.contextmanager
def transaction_access():
    global _UPDATING
    previous = _UPDATING
    _UPDATING = True
    try:
        yield
    finally:
        _UPDATING = previous


def lifecycle_guard():
    import om_hold
    om_hold.assert_no_hold('orca.lifecycle')
    if _UPDATING:
        return
    if incomplete():
        raise ValueError('Incomplete Orca update; use omctl host orca update-recover apply before lifecycle changes.')


def incomplete() -> bool:
    """An Orca update transaction stopped before a terminal phase (recovery is still owed)."""
    journal = read_journal()
    return bool(journal) and journal['phase'] not in TERMINAL



def version(value):
    if not isinstance(value, str) or not VERSION.fullmatch(value):
        raise ValueError('Expected an exact stable vX.Y.Z version.')
    return value


def release_metadata(data):
    if not isinstance(data, dict) or data.get('draft') is not False or data.get('prerelease') is not False or not data.get('published_at'):
        raise ValueError('Upstream release is not a published stable release.')
    try:
        published = datetime.datetime.fromisoformat(data['published_at'].replace('Z', '+00:00'))
        if published.tzinfo is None or type(data.get('id')) is not int or data['id'] <= 0:
            raise ValueError('Invalid release publication identity.')
    except (AttributeError, TypeError, ValueError):
        raise ValueError('Invalid release publication identity.') from None
    tag = version(data.get('tag_name'))
    assets = data.get('assets')
    if not isinstance(assets, list):
        raise ValueError('Release assets are missing.')
    matches = [a for a in assets if isinstance(a, dict) and a.get('name') == 'orca-linux.AppImage']
    if len(matches) != 1:
        raise ValueError('Expected exactly one x86-64 Orca AppImage.')
    a = matches[0]
    url = f'https://github.com/stablyai/orca/releases/download/{tag}/orca-linux.AppImage'
    digest = a.get('digest')
    if a.get('browser_download_url') != url or not isinstance(digest, str) or not re.fullmatch(r'sha256:[a-fA-F0-9]{64}', digest):
        raise ValueError('Missing or mismatched official asset URL/digest; no unverified fallback.')
    size = a.get('size')
    if type(size) is not int or not 0 < size <= MAX_IMAGE_BYTES or type(a.get('id')) is not int or a['id'] <= 0:
        raise ValueError('Invalid asset identity or size.')
    return {'version': tag, 'url': url, 'sha256': digest[7:].lower(), 'size': size,
            'release_id': data.get('id'), 'asset_id': a['id']}


class HTTPSOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith('https://'):
            raise ValueError('Refusing non-HTTPS redirect.')
        if urlsplit(req.full_url).hostname == 'downloads.orca.dev':
            if urlsplit(newurl).netloc != 'downloads.orca.dev':
                raise ValueError('Refusing an Orca vendor redirect outside downloads.orca.dev.')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def response(url, *, image_timing=None):
    timeout = 30
    if image_timing is None:
        from om_orca_maintenance import probe_timeout
        timeout = probe_timeout(timeout)
    accept = 'application/vnd.github+json' if url.startswith('https://api.github.com/') else 'application/octet-stream'
    request = urllib.request.Request(url, headers={'Accept': accept, 'User-Agent': 'omctl'})
    if image_timing is not None:
        with _image_sockets(image_timing) as watch_socket:
            return urllib.request.build_opener(HTTPSOnly(), _ImageHTTPSHandler(image_timing, watch_socket)).open(
                request, timeout=timeout)
    return urllib.request.build_opener(HTTPSOnly()).open(request, timeout=timeout)


class GitHubUnavailable(ValueError):
    """GitHub could not serve the resource, as distinct from invalid published metadata."""


def source_unavailable(error):
    if isinstance(error, HTTPError):
        return (error.code in {404, 410, 429} or 500 <= error.code < 600
                or error.code == 403 and (error.headers or {}).get('X-RateLimit-Remaining') == '0')
    return not isinstance(error, ssl.SSLError) and not isinstance(getattr(error, 'reason', None), ssl.SSLError)


def github_release(url, failure):
    try:
        with response(url) as r:
            raw = r.read(2 * 1024**2 + 1)
        if len(raw) > 2 * 1024**2:
            raise ValueError('Upstream metadata is too large.')
        return release_metadata(json.loads(raw))
    except OSError as error:
        detail = f'HTTP {error.code}' if isinstance(error, HTTPError) else type(error).__name__
        failure_type = GitHubUnavailable if source_unavailable(error) else ValueError
        if isinstance(error, HTTPError):
            error.close()
        raise failure_type(f'{failure} ({detail}).') from None
    except (ValueError, RecursionError) as error:
        raise ValueError(f'{failure} ({type(error).__name__}).') from None


def discover(*, inspect_vendor=True):
    try:
        return github_release(API, 'Latest stable discovery failed; no installed state changed')
    except GitHubUnavailable as error:
        if not inspect_vendor:
            raise
        return vendor_latest(error)


def release_by_tag(tag):
    """Metadata for one exact reviewed tag, validated the same way as latest."""
    tag = version(tag)
    selected = github_release(API.rsplit('/', 1)[0] + '/tags/' + tag,
                              f'Release {tag} could not be fetched; no installed state changed')
    if selected['version'] != tag:
        raise ValueError('Upstream answered with ' + selected['version'] + ' for tag ' + tag + '.')
    return selected


def tag_or_vendor(tag):
    try:
        return release_by_tag(tag)
    except GitHubUnavailable as error:
        return vendor_latest(error)


def artifact_facts(artifact):
    return f"{artifact['version']}, {artifact['size']} bytes, SHA-256 {artifact['sha256']}"


def published_release(tag):
    """Find the bytes the pin reader would publish for an exact installed version."""
    selected = tag_or_vendor(tag)
    if selected.get('url') == VENDOR:
        if selected['version'] != tag:
            raise ValueError(f'Vendor latest is {artifact_facts(selected)}. Expected {tag}; pin move required.')
        accepted = accepted_appimage(tag)
        if selected['size'] != accepted['size'] or selected['sha256'] != accepted['sha256']:
            raise ValueError(f'Vendor AppImage {artifact_facts(selected)} differs from the accepted install '
                             f'({artifact_facts(accepted)}).')
    return selected


def verify_pin(selected, tag, sha256, size):
    if selected['version'] != tag or selected['sha256'] != sha256 or selected['size'] != size:
        expected = artifact_facts({'version': tag, 'sha256': sha256, 'size': size})
        detail = 'A pin move is required. ' if selected['version'] != tag else ''
        raise ValueError(f'{detail}AppImage is {artifact_facts(selected)}, not the reviewed {expected}. Nothing was installed.')


def pinned_release(tag, sha256, size, *, inspect_vendor=True):
    version(tag)
    if not isinstance(sha256, str) or not re.fullmatch('[a-f0-9]{64}', sha256) or type(size) is not int or not 0 < size <= MAX_IMAGE_BYTES:
        raise ValueError('The reviewed Orca pin needs a valid SHA-256 and AppImage size; nothing was installed.')
    try:
        selected = release_by_tag(tag)
    except GitHubUnavailable as error:
        if not inspect_vendor:
            return {'version': tag, 'sha256': sha256, 'size': size, 'url': VENDOR, 'github_failure': str(error)}
        selected = vendor_latest(error)
    verify_pin(selected, tag, sha256, size)
    return dict(selected, allow_vendor_fallback=selected['url'] != VENDOR)


@update_progress('Orca')
def install_pinned_release(tag, sha256, size):
    """First-time installation of the reviewed Orca release on a machine without one.

    The protected updater needs a healthy running previous release to roll back to;
    a fresh machine has none, so this is the bootstrap: download and verify by tag,
    stage into root-owned storage, promote by atomic pointer swap, repoint the
    launchers, and leave a terminal journal entry so later lifecycle guards see a
    finished transaction. Refused when a current release exists: upgrades are apply()."""
    if (ROOT / 'current').exists() or (ROOT / 'current').is_symlink():
        raise ValueError('Orca is already installed under ' + str(ROOT) + '; use the protected updater to change it.')
    import om_hold
    om_hold.assert_no_hold('orca.update.install')
    selected = pinned_release(tag, sha256, size, inspect_vendor=False)
    transaction_id = uuid.uuid4().hex
    (ROOT / 'releases').mkdir(parents=True, exist_ok=True)
    staged = prepare(selected, transaction_id)
    j = {'schema_version': 1, 'id': transaction_id, 'kind': 'first-install', 'selected': selected,
         'staged': str(staged), 'previous': None, 'old_invocation': None, 'policy': {}, 'profiles': [],
         'launchers': {}}
    save(j, 'promoting')
    target = ROOT / 'releases' / selected['version']
    if target.exists() or target.is_symlink():
        raise ValueError('Release directory already exists; inspect it, never overwrite it.')
    _effect_check(mutating=True)
    os.rename(staged, target)
    fsync_directory(target.parent)
    replace_link(ROOT / 'current', str(target))
    for path, link_target in launchers().items():
        path.parent.mkdir(parents=True, exist_ok=True)
        replace_link(path, link_target)
    validate_release(ROOT / 'current', selected['version'])
    atomic(ROOT / 'VERSION', selected['version'] + '\n')
    fsync_directory(ROOT)
    save(j, 'accepted')
    echo('Orca ' + selected['version'] + ' installed from the reviewed pin; not started.')
    return selected


def failure_detail(error):
    from om_redact import sanitize
    return sanitize(type(error).__name__ + ': ' + str(error))[0][:500]


def fsync_tree(root):
    if not root.exists():
        return
    paths = [root, *root.rglob('*')] if root.is_dir() else [root]
    for p in reversed(paths):
        if p.is_symlink():
            continue
        fd = os.open(p, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    fsync_directory(root.parent)


def digest_file(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def package_version(release):
    """Read only the bounded ASAR header and package entry, never execute metadata."""
    with (release / 'resources/app.asar').open('rb') as f:
        return asar_version(f)


def asar_version(f):
    words = struct.unpack('<4I', f.read(16))
    if not 0 < words[3] <= 32 * 1024**2 or words[1] < words[3] + 8:
        raise ValueError('Invalid ASAR header.')
    header = json.loads(f.read(words[3]))
    entry = header['files']['package.json']
    size, offset = int(entry['size']), int(entry['offset'])
    if not 0 < size <= 1024**2 or offset < 0:
        raise ValueError('Invalid package metadata extent.')
    f.seek(8 + words[1] + offset)
    return version('v' + json.loads(f.read(size))['version'])


def require_unsquashfs():
    if not os.access('/usr/bin/unsquashfs', os.X_OK):
        raise ValueError('Missing unsquashfs (Arch package squashfs-tools).')


def appimage_version(image):
    """Read app.asar through the system SquashFS reader, with no AppImage execution."""
    from om_orca_maintenance import probe_timeout
    with image.open('rb') as f:
        header = f.read(64)
        if len(header) != 64 or header[:6] != b'\x7fELF\x02\x01' or header[8:11] != b'AI\x02' or header[18:20] != b'\x3e\x00':
            raise ValueError('Expected an x86-64 type 2 AppImage.')
        sections, section_size, count = struct.unpack_from('<Q10xHH', header, 40)
        table_end = sections + section_size * count
        max_offset = image.stat().st_size - 4
        if sections < 64 or section_size != 64 or count == 0 or table_end > max_offset:
            raise ValueError('Invalid AppImage ELF section table.')
        # The Type 2 runtime includes the end of the last ELF section in the payload offset.
        f.seek(table_end - section_size + 24)
        last_offset, last_size = struct.unpack('<QQ', f.read(16))
        offset = max(table_end, last_offset + last_size)
        if offset > max_offset:
            raise ValueError('Invalid AppImage ELF section extent.')
        f.seek(offset)
        if f.read(4) != b'hsqs':
            raise ValueError('AppImage SquashFS header is missing.')
    require_unsquashfs()
    # The caller stores the image in a private, non-writable directory. The reader
    # needs only the image, and may write only its bounded stdout to this anonymous file.
    command = as_owner(['/usr/bin/prlimit', f'--fsize={MAX_ASAR_BYTES}', '--',
                        '/usr/bin/unsquashfs', '-processors', '1', '-offset', str(offset),
                        '-cat', str(image), 'resources/app.asar'])
    with tempfile.TemporaryFile(dir='/tmp') as output:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
                                timeout=probe_timeout(60))
        if result.returncode:
            raise ValueError('Could not read resources/app.asar from the AppImage.')
        output.seek(0)
        try:
            return asar_version(output)
        except (ValueError, KeyError, TypeError, RecursionError, OverflowError, struct.error):
            raise ValueError('Invalid embedded Orca package metadata.') from None


def cli_version(release, scratch=None):
    # --version runs in Electron's Node mode. No real owner profile or credentials.
    home = str(scratch or '/nonexistent/om-orca-version-probe')
    args = ['env', '-i', 'PATH=/usr/bin:/bin', 'HOME=' + home,
            'XDG_CONFIG_HOME=' + home + '/config', 'XDG_CACHE_HOME=' + home + '/cache',
            str(release / 'resources/bin/orca-ide'), '--version']
    rc, out = _probe_capture(as_owner(args))
    if rc:
        raise ValueError('Orca executable version probe failed.')
    return version('v' + out.strip().removeprefix('v'))


def validate_release(release, expected, scratch=None):
    for rel in ('resources', 'resources/bin'):
        if (release / rel).is_symlink():
            raise ValueError('Unexpected symlink in release layout.')
    for rel in ('AppRun', 'orca-ide', 'resources/bin/orca-ide', 'resources/app.asar',
                'resources/app.asar.unpacked/out/cli/index.js'):
        p = release / rel
        if p.is_symlink() or not p.is_file() or not p.resolve().is_relative_to(release.resolve()):
            raise ValueError('Missing or escaping Orca release file: ' + rel)
    with (release / 'orca-ide').open('rb') as f:
        elf = f.read(20)
    if len(elf) != 20 or elf[:6] != b'\x7fELF\x02\x01' or int.from_bytes(elf[18:20], 'little') != 62:
        raise ValueError('Orca executable is not Linux x86-64 ELF.')
    packaged = package_version(release)
    if packaged != expected:
        raise ValueError(f'Staged AppImage contains {packaged}; expected {expected}.')
    if cli_version(release, scratch) != expected:
        raise ValueError('Staged package/executable version disagrees with selected release.')


def native_path(path):
    for p in [path, *path.parents]:
        if p.is_symlink():
            raise ValueError('Native state path contains a symlink; refusing.')


def inventory(root):
    """No external symlinks, special files or hard-linked regular files in backups."""
    items = {}
    try:
        root.lstat()
    except FileNotFoundError:
        return items
    for p in [root, *sorted(root.rglob('*'))] if root.is_dir() and not root.is_symlink() else [root]:
        st = p.lstat()
        rel = '.' if p == root else str(p.relative_to(root))
        row = {'mode': stat.S_IMODE(st.st_mode), 'uid': st.st_uid, 'gid': st.st_gid}
        if stat.S_ISLNK(st.st_mode):
            raise ValueError('Symlinked profile state is ambiguous; refusing backup.')
        if stat.S_ISDIR(st.st_mode):
            row['kind'] = 'directory'
        elif stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
            row.update(kind='file', sha256=digest_file(p))
        else:
            raise ValueError('Special or hard-linked profile state cannot be backed up safely.')
        items[rel] = row
    return items


def service():
    required = ('ActiveState', 'MainPID', 'InvocationID', 'ControlGroup')
    fields = [*required, 'KillMode', 'Result']
    rc, out = _probe_capture(['systemctl', 'show', 'orca-serve.service', *['-p' + f for f in fields]])
    props = dict(line.split('=', 1) for line in out.splitlines() if '=' in line)
    if rc or any(f not in props for f in required):
        raise ValueError('Cannot inspect Orca service state.')
    return props


def launchers():
    cli = str(ROOT / 'current/resources/bin/orca-ide')
    result = {HOME / '.local/bin' / n: cli for n in ('orca', 'orca-ide')}
    result.update({pathlib.Path('/usr/local/bin') / n: cli for n in ('orca', 'orca-ide')})
    result[pathlib.Path('/usr/local/bin/orca-app')] = str(ROOT / 'current/AppRun')
    optional = HOME / '.local/bin/orca-app'
    if optional.exists() or optional.is_symlink():
        result[optional] = str(ROOT / 'current/AppRun')
    return result


#: Where server_pid reads processes (a seam for tests).
PROC = pathlib.Path('/proc')


def _exe_name(pid) -> str:
    """The base name of a process's executable, by readlink (a replaced file reads "name (deleted)")."""
    return os.path.basename(os.readlink(PROC / str(pid) / 'exe')).removesuffix(' (deleted)')


def server_pid(main: int) -> int:
    """Orca's server process: the unit's main process when it runs orca-ide itself, otherwise (catatonit, 4.3.32,
    even after a package upgrade replaced its file) the init's orca-ide child that started first and runs `serve`.
    Orphans the init adopts descend from the server and start after it, a live orca CLI among them (R4332-01/02)."""
    try:
        if _exe_name(main) == 'orca-ide':
            return main
        children = (PROC / str(main) / 'task' / str(main) / 'children').read_text().split()
    except OSError as error:
        raise ValueError('Orca\'s main process cannot be inspected (' + type(error).__name__ + ').') from None
    servers = []
    for child in children:
        try:
            if _exe_name(child) != 'orca-ide':
                continue
            started = int((PROC / child / 'stat').read_text().rsplit(')', 1)[1].split()[19])
            servers.append((started, int(child)))
        except (OSError, ValueError, IndexError):
            continue                    # a zombie being reaped has no executable
    if not servers:
        raise ValueError('Orca\'s namespace init has no Orca child; the server is not identified.')
    first = min(servers)[1]
    try:
        if b'serve' not in (PROC / str(first) / 'cmdline').read_bytes().split(b'\0'):
            raise ValueError('Orca\'s first child under the namespace init is not its server.')
    except OSError as error:
        raise ValueError('Orca\'s server process cannot be inspected (' + type(error).__name__ + ').') from None
    return first


def runtime_identity(release, props):
    """Bind the versioned files to the actual server process, not a new CLI process."""
    main = int(props['MainPID'])
    if props['ActiveState'] != 'active' or main <= 0 or not props['InvocationID']:
        raise ValueError('Orca is not an active identifiable invocation.')
    pid = server_pid(main)
    proc = pathlib.Path('/proc') / str(pid)
    exe = proc / 'exe'
    expected = release / 'orca-ide'
    if exe.resolve(strict=True) != expected.resolve(strict=True) or not os.path.samestat(exe.stat(), expected.stat()):
        raise ValueError('Running Orca executable is not the selected release inode.')
    cg = props['ControlGroup']
    if not cg or ('0::' + cg) not in (proc / 'cgroup').read_text().splitlines():
        raise ValueError('Server process is not in the expected service cgroup.')
    if service() != props:
        raise ValueError('Orca invocation changed during inspection.')
    return {'pid': pid, 'invocation_id': props['InvocationID'], 'version': package_version(release)}


def installed():
    target = (ROOT / 'current').resolve(strict=True)
    if not (ROOT / 'current').is_symlink() or target.parent != ROOT / 'releases':
        raise ValueError('Unexpected current-release layout.')
    tag = version(target.name)
    for p in (target, target / 'orca-ide', target / 'resources', target / 'resources/app.asar',
              target / 'resources/bin', target / 'resources/bin/orca-ide'):
        st = p.lstat()
        if p.is_symlink() or st.st_uid != 0 or st.st_mode & 0o022:
            raise ValueError('Release identity files are not immutable root-owned files.')
    marker = (ROOT / 'VERSION').read_text().strip()
    executable = cli_version(target)
    if marker != tag or package_version(target) != tag or executable != tag:
        raise ValueError('Marker, current symlink, package and executable disagree.')
    for path, desired in launchers().items():
        if not path.is_symlink() or path.resolve(strict=True) != pathlib.Path(desired).resolve(strict=True):
            raise ValueError('Managed Orca launcher does not resolve to current: ' + str(path))
    props = service()
    identity = runtime_identity(target, props) if props['ActiveState'] == 'active' else None
    if props['ActiveState'] not in ('active', 'inactive'):
        raise ValueError('Orca service is in a transitional or failed state.')
    return {'version': tag, 'marker': marker, 'cli_version': executable,
            'release': str(target), 'runtime': identity, 'service': props['ActiveState']}


def process_stamp(pid):
    proc = pathlib.Path('/proc') / str(pid)
    if proc.stat().st_uid != 0:
        raise ValueError('Update controller is not root-owned.')
    # comm can contain spaces or parentheses; fields after the final ')' start at 3.
    return (proc / 'stat').read_text().rsplit(')', 1)[1].split()[19]


def _boottime():
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def authorize_start(j):
    _effect_check(mutating=True)
    """Allow the next Orca start for this transaction only, on this boot, for START_WINDOW seconds."""
    atomic(START_AUTHORIZATION, json.dumps({'schema_version': 1, 'transaction_id': j['id'], 'boot_id': boot_id(),
                                            'not_after': _boottime() + START_WINDOW}) + '\n', 0o644)


def revoke_start():
    _effect_check(mutating=True)
    START_AUTHORIZATION.unlink(missing_ok=True)


def start_authorized(status) -> bool:
    """True only for a start the running controller asked for: a root-owned, unexpired record naming
    this transaction and this boot. Anything unreadable or odd is no authorization."""
    try:
        st = START_AUTHORIZATION.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o022:
            return False
        record = json.loads(START_AUTHORIZATION.read_text())
        return (record.get('schema_version') == 1 and record.get('transaction_id') == status.get('transaction_id')
                and record.get('boot_id') == boot_id() and status.get('boot_id') == record.get('boot_id')
                and isinstance(record.get('not_after'), (int, float)) and _boottime() <= record['not_after'])
    except (OSError, ValueError, AttributeError):
        return False


def public_state():
    try:
        st = PUBLIC_STATE.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o022:
        raise ValueError('Invalid update status ownership or mode.')
    return json.loads(PUBLIC_STATE.read_text())


def accepted_appimage(tag):
    """Read the accepted artifact identity for the release still installed."""
    tag = version(tag)
    state = public_state()
    if not isinstance(state, dict):
        state = {}
    artifact = state.get('accepted_appimage')
    schema = state.get('schema_version')
    transaction = state.get('transaction_id')
    if (type(schema) is not int or schema != 1
            or not isinstance(transaction, str) or not re.fullmatch('[a-f0-9]{32}', transaction)
            or state.get('phase') != 'accepted' or state.get('expected_version') != tag or not isinstance(artifact, dict)
            or artifact.get('version') != tag or not isinstance(artifact.get('sha256'), str)
            or not re.fullmatch('[a-f0-9]{64}', artifact['sha256'])
            or type(artifact.get('size')) is not int or not 0 < artifact['size'] <= MAX_IMAGE_BYTES):
        raise ValueError(f'No accepted AppImage receipt for installed Orca {tag}; vendor pins are held.')
    current, marker, release = ROOT / 'current', ROOT / 'VERSION', ROOT / 'releases' / tag
    native_path(release)
    native_path(marker)
    for path in (ROOT, release.parent, release, marker):
        info = path.lstat()
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError('The current Orca release identity is not root-owned and protected.')
    if (not current.is_symlink() or current.lstat().st_uid != 0 or current.resolve(strict=True) != release
            or not release.is_dir() or not marker.is_file() or marker.read_text().strip() != tag
            or public_state() != state):
        raise ValueError(f'The accepted AppImage receipt no longer names the current Orca release {tag}.')
    return artifact


def startup_guard():
    """Called by systemd before AppRun; no secrets are in the public status record."""
    import om_hold
    om_hold.assert_no_hold('orca.start')
    status = public_state()
    if status is None:
        return  # No state file: no update has ever run, so none can be interrupted.
    if status.get('phase') not in TERMINAL and not start_authorized(status):
        raise ValueError('Interrupted Orca update: run omctl host orca update-recover apply in an owner shell.')
    # Completed transactions are history. A later explicit pinned installer may
    # select another reviewed release; still require its marker and pointer to agree.
    expected = version((ROOT / 'VERSION').read_text().strip() if status.get('phase') in TERMINAL
                       else status['expected_version'])
    if (ROOT / 'current').resolve().name != expected or (ROOT / 'VERSION').read_text().strip() != expected:
        raise ValueError('Orca startup blocked: update pointers are inconsistent.')


def read_journal():
    p = STATE / 'transaction.json'
    try:
        st = p.lstat()
    except FileNotFoundError:
        return None
    native_path(STATE)
    directory = STATE.stat()
    if directory.st_uid != 0 or directory.st_mode & 0o077:
        raise ValueError('Update journal directory is not private and root-owned.')
    if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o077:
        raise ValueError('Update journal is not a private root-owned file.')
    j = json.loads(p.read_text())
    if j.get('schema_version') != 1 or not re.fullmatch('[a-f0-9]{32}', j.get('id', '')):
        raise ValueError('Unsupported update journal.')
    return j


def save(j, phase):
    _effect_check()  # factual journal writes do not redeem another lifecycle effect
    _write_journal(j, phase, write=atomic)


def _write_journal(j, phase, *, write, previous=None):
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    if STATE.is_symlink() or STATE.stat().st_uid != 0 or STATE.stat().st_mode & 0o077:
        raise ValueError('Update state must be a private root-owned directory.')
    j['phase'] = phase
    text = json.dumps(j, indent=2) + '\n'
    write(STATE / (j['id'] + '.json'), text, 0o600)
    current = STATE / 'transaction.json'
    settling = phase == 'not-stopped'
    if not settling:
        write(current, text, 0o600)
    if previous is not None:
        j, phase = previous, previous['phase']
        text = json.dumps(j, indent=2) + '\n'
    target_phase = phase in ('promoted', 'accepted')
    public = {'schema_version': 1, 'transaction_id': j['id'], 'phase': phase,
              'expected_version': j['selected']['version'] if target_phase else j['previous'],
              'boot_id': boot_id(), 'controller_pid': os.getpid(),
              'controller_start': process_stamp(os.getpid())}
    if phase == 'accepted':
        public['accepted_appimage'] = {key: j['selected'][key] for key in ('version', 'size', 'sha256')}
    if 'retention' in j:
        public['retention'] = j['retention']
    write(PUBLIC_STATE, json.dumps(public) + '\n', 0o644)
    if settling:
        # Keep the provisional private journal interrupted until the public receipt is durable.
        fsync_directory(PUBLIC_STATE.parent)
        write(current, text, 0o600)
    # atomic() fsyncs file contents; also persist the directory entry at boundaries.
    fsync_directory(STATE)
    if not settling:
        fsync_directory(PUBLIC_STATE.parent)


def record_failure(j, phase):
    # A full/read-only filesystem must not skip the subsequent rollback/stop attempt.
    try:
        save(j, phase)
    except Exception as error:
        if isinstance(j, dict) and j.get('stop_attempted') is True:
            # Factual stop-attempt evidence must still persist under the updater lock even when
            # effect authority was revoked mid-stop (e.g. Admin.cancel during systemctl stop timeout).
            try:
                _write_journal(j, phase, write=_native_atomic)
                return
            except Exception as fallback_error:
                error = fallback_error
        echo('Could not persist failure detail: ' + failure_detail(error), file=sys.stderr)


def verify_policy_files():
    """Verify immutable unit/drop-in files on disk and systemd's exact loaded DropInPaths set."""
    import om_orca
    from om_policy import orca_dropins
    from om_core import config
    expected = {om_orca.UNIT: (pathlib.Path(__file__).parents[1] / 'templates/orca-serve.service').read_text()}
    expected.update({om_orca.DROP / n: text for n, text in orca_dropins(config(), HOME).items()})
    for p, text in expected.items():
        st = p.lstat()
        if p.is_symlink() or not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o022 or p.read_text() != text:
            raise ValueError('OS policy drift; review it separately before updating.')
    # Unknown effective overrides are refused, even when they weaken no known flag.
    rc, paths = _probe_capture(['systemctl', 'show', 'orca-serve.service', '-pDropInPaths', '--value'])
    if rc or set(paths.split()) != {str(p) for p in expected if p != om_orca.UNIT}:
        raise ValueError('Unexpected or unreadable Orca service drop-ins.')
    return expected


def policy_snapshot(allow_pending=False):
    """The digests of the CE policy on disk, verified against what systemd loaded.

    `allow_pending` is for a plan whose run activates the staged policy itself before
    the update starts; the update proper refuses beside staged policy unless the
    marker is proved stale for the running trusted invocation."""
    import om_orca
    marker = om_orca.pending()
    retire = False
    if marker:
        if om_orca.stale_pending_marker(marker=marker):
            retire = bool(_MANAGEMENT_DEPTH and _UPDATING)
        elif not allow_pending:
            raise ValueError('Activate or resolve pending OS policy before updating Orca.')
    expected = verify_policy_files()
    st = om_orca.status()
    if not st['inspected'] or st['errors']:
        raise ValueError('Effective Orca policy validation failed.')
    if retire:
        retired = om_orca.retire_stale_pending()
        if retired['status'] not in ('retired', 'absent') and not allow_pending:
            raise ValueError('Activate or resolve pending OS policy before updating Orca.')
    return {str(p): digest_file(p) for p in expected}


def assert_policy(snapshot, allow_pending=False):
    if policy_snapshot(allow_pending) != snapshot:
        raise ValueError('OS policy changed during the update; no policy widening is permitted.')


def owner_admin():
    require_host(DEV_HOST)
    from om_context import inspect
    ctx = inspect(os.getpid())
    if ctx.get('no_new_privileges') != 0 or '/orca-serve.service' in ctx.get('cgroup', '') or '/om-agent-' in ctx.get('cgroup', ''):
        raise ValueError('Use a separate owner administration shell, outside Orca/coding workers.')
    if os.uname().machine != 'x86_64':
        raise ValueError('Only the fixed x86-64 appliance is supported.')


GOVR_CGROUP = re.compile(r'/om\.slice/om-gov\.slice/om-govr-[0-9a-f]{12}-[1-9][0-9]?\.service')


def governed_admin(cgroup_file=pathlib.Path('/proc/self/cgroup')):
    """A CE root operation unit (om-govr-*) may update Orca without the DRAINED prompt: its own drain gate
    answers for it. Root, CE's installed code, outside Orca and every worker; nothing else qualifies."""
    require_host(DEV_HOST)
    cgroup = ''
    for line in cgroup_file.read_text().splitlines():
        if line.startswith('0::'):
            cgroup = line[3:]
    if os.geteuid() != 0 or not GOVR_CGROUP.fullmatch(cgroup):
        raise ValueError('Only an OS operation unit updates Orca this way; from a shell use omctl host orca update apply.')
    if os.uname().machine != 'x86_64':
        raise ValueError('Only the fixed x86-64 appliance is supported.')


def select(target):
    """The release an update installs: GitHub's latest stable, or the reviewed pin with its digest."""
    pins = json.loads((pathlib.Path(__file__).parents[1] / 'templates/toolchain.json').read_text())
    if target == 'latest':
        selected = discover()
        if selected.get('url') == VENDOR:
            verify_pin(selected, pins['orca'], pins['orca_sha256'], pins['orca_size'])
        return selected
    if target != 'reviewed':
        raise ValueError('Unknown Orca target ' + repr(target) + '.')
    return pinned_release(pins['orca'], pins['orca_sha256'], pins['orca_size'])


def observed_versions():
    result = {}
    readers = {'marker': lambda: version((ROOT / 'VERSION').read_text().strip()),
               'symlink': lambda: version((ROOT / 'current').resolve(strict=True).name),
               'cli': lambda: cli_version((ROOT / 'current').resolve(strict=True))}
    for name, read in readers.items():
        try:
            result[name] = read()
        except (OSError, ValueError):
            result[name] = None
    return result


def plan(allow_pending=False, selected=None):
    selected = selected or discover()
    current = None
    error = None
    try:
        current = installed()
        policy_snapshot(allow_pending)
    except (OSError, ValueError, KeyError, struct.error) as error_detail:
        error = 'Installation/runtime/policy inspection failed: ' + failure_detail(error_detail)
    try:
        transaction = public_state()
        if transaction and transaction.get('phase') not in TERMINAL:
            error = 'Incomplete update transaction; recovery is required.'
    except (OSError, ValueError):
        error = 'Update transaction state cannot be verified.'
    pins = json.loads((pathlib.Path(__file__).parents[1] / 'templates/toolchain.json').read_text())
    pin = pins['orca']
    action = 'blocked' if error else 'update'
    if current and not current['runtime']:
        error, action = 'A healthy running previous release is required.', 'blocked'
    if current:
        old = tuple(map(int, VERSION.fullmatch(current['version']).groups()))
        new = tuple(map(int, VERSION.fullmatch(selected['version']).groups()))
        if old > new:
            error, action = 'Installed version is newer; automatic downgrade refused.', 'blocked'
        elif old == new and not error:
            action = 'current' if current['runtime'] else 'blocked'
    if selected.get('url') == VENDOR:
        try:
            verify_pin(selected, pin, pins['orca_sha256'], pins['orca_size'])
        except ValueError as mismatch:
            error, action = str(mismatch), 'blocked'
    return {'schema_version': 1, 'current': current, 'observed_versions': observed_versions(), 'rebuild_pin': pin, 'latest': selected,
            'action': action, 'detail': error, 'client_reconnect': 'NOT_TESTED'}


class _ImageTime:
    def __init__(self):
        self.last_byte = time.monotonic()
        self.deadline = self.last_byte + IMAGE_DEADLINE_SECONDS
        self.guard = threading.RLock()

    def expires(self):
        return min(self.deadline, self.last_byte + IMAGE_STALL_SECONDS)

    def remaining(self, *, progress=False):
        with self.guard:
            now = time.monotonic()
            if now >= self.deadline:
                raise ValueError('AppImage download exceeded its deadline.')
            if now >= self.last_byte + IMAGE_STALL_SECONDS:
                raise ValueError(f'AppImage download received no bytes for {IMAGE_STALL_SECONDS:g} seconds.')
            if progress:
                self.last_byte = now
            return self.expires() - now


@contextlib.contextmanager
def _image_sockets(timing):
    """Interrupt blocked socket I/O even if headers or redirect bodies keep trickling in."""
    done = threading.Event()
    sockets = []

    def watch(sock):
        with timing.guard:
            timing.remaining()
            # TLS takes ownership of the original fd. Keep a handle for shutdown through TLS wrapping.
            sockets.append(socket.fromfd(sock.fileno(), sock.family, sock.type, sock.proto))

    def interrupt():
        while not done.wait(max(0, timing.expires() - time.monotonic())):
            with timing.guard:
                if time.monotonic() >= timing.expires():
                    for sock in sockets:
                        with contextlib.suppress(OSError):
                            sock.shutdown(socket.SHUT_RDWR)
                    return

    watchdog = threading.Thread(target=interrupt)
    watchdog.start()
    try:
        yield watch
    finally:
        done.set()
        watchdog.join()
        for sock in sockets:
            sock.close()


class _ImageHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, timing, watch_socket):
        super().__init__()
        self.timing = timing
        self.watch_socket = watch_socket

    def https_open(self, request):
        def connection(*args, **kwargs):
            conn = HTTPSConnection(*args, **kwargs)
            conn._create_connection = self.connect
            return conn

        return self.do_open(connection, request, context=self._context)

    def connect(self, address, timeout, source_address):
        # The OS resolver can outlast socket timeouts. Only resolution runs in this worker,
        # so a late DNS answer cannot make another connection after the transfer fails.
        resolved = Future()

        def resolve():
            try:
                resolved.set_result(socket.getaddrinfo(*address, 0, socket.SOCK_STREAM))
            except Exception as error:
                resolved.set_exception(error)

        self.timing.remaining()
        threading.Thread(target=resolve, daemon=True).start()
        addresses = resolved.result(timeout=self.timing.remaining())
        error = OSError('No addresses for AppImage download.')
        for family, kind, proto, _, target in addresses:
            try:
                with contextlib.ExitStack() as opened:
                    sock = opened.enter_context(socket.socket(family, kind, proto))
                    sock.settimeout(min(timeout, self.timing.remaining()))
                    if source_address:
                        sock.bind(source_address)
                    self.watch_socket(sock)
                    sock.connect(target)
                    self.timing.remaining()
                    opened.pop_all()
                    return sock
            except OSError as failure:
                error = failure
        raise error


def _open_image(url, timing):
    try:
        source = response(url, image_timing=timing)
    except Exception as error:
        try:
            timing.remaining()
        except ValueError as expired:
            if isinstance(error, HTTPError):
                error.close()
            raise expired from None
        raise
    try:
        timing.remaining()
    except ValueError:
        source.close()
        raise
    return source


@contextlib.contextmanager
def _image_reader(source, timing):
    sockets = contextlib.nullcontext()
    if isinstance(source, HTTPResponse) and source.fp is not None:
        sock = source.fp.raw._sock  # urllib's HTTPResponse wraps the HTTPS socket in a BufferedReader
        sock.settimeout(None)  # the opener's shorter socket timeout applies only to response opening
        read = source.read1  # return available payload without waiting for an entire chunk
        sockets = _image_sockets(timing)
    else:
        read = source.read

    def read_chunk(size):
        timing.remaining()
        try:
            chunk = read(size)
        except OSError:
            timing.remaining()
            raise
        timing.remaining(progress=bool(chunk))
        return chunk

    with sockets as watch:
        if watch is not None:
            watch(sock)
        yield read_chunk


def stream_image(source, dest, limit, *, timing=None):
    count = 0
    with source as r, _image_reader(r, timing or _ImageTime()) as read, dest.open('xb') as f:
        while chunk := read(1024**2):
            count += len(chunk)
            if count > limit:
                raise ValueError(f'AppImage download stopped after {count} bytes (limit {limit} bytes).')
            f.write(chunk)
        f.flush()
        os.fsync(f.fileno())


def completed_image(image):
    size = image.stat().st_size
    update_bytes(size)
    return size, digest_file(image)


@contextlib.contextmanager
def governed_vendor_source(check):
    """Retain one verified vendor observation for the lifetime of this maintenance operation."""
    with contextlib.ExitStack() as stack:
        artifact = None

        def observe(github_error, timing):
            nonlocal artifact
            if artifact is None:
                artifact = stack.enter_context(
                    _fetch_vendor_artifact(github_error, check, timing))
            else:
                check()
            return artifact

        token = _GOVERNED_VENDOR.set(observe)
        try:
            yield
        finally:
            _GOVERNED_VENDOR.reset(token)


@contextlib.contextmanager
def vendor_artifact(github_error, check=lambda: None, *, timing=None):
    observe = _GOVERNED_VENDOR.get()
    if observe is not None:
        yield observe(github_error, timing)
    else:
        with _fetch_vendor_artifact(github_error, check, timing) as artifact:
            yield artifact


@contextlib.contextmanager
def _fetch_vendor_artifact(github_error, check, timing):
    from om_hold import StageDHoldError

    with tempfile.TemporaryDirectory(prefix='om-orca-probe-', dir='/var/tmp') as directory:
        try:
            require_unsquashfs()
            image = pathlib.Path(directory) / 'orca.AppImage'
            timing = timing or _ImageTime()
            stream_image(_open_image(VENDOR, timing), image, MAX_IMAGE_BYTES, timing=timing)
            check()
            size, digest = completed_image(image)
            # With root callers, as_owner must be able to open the image for reading.
            # Neither the owner nor the image parser may change its root-owned bytes.
            if os.geteuid() == 0:
                image.chmod(0o444)
                image.parent.chmod(0o711)
            facts = {'version': appimage_version(image), 'size': size, 'sha256': digest, 'url': VENDOR}
        except HTTPError as error:
            error.close()
            detail = f'HTTP {error.code}'
        except (OSError, subprocess.SubprocessError) as error:
            detail = type(error).__name__
        except StageDHoldError:
            raise
        except ValueError as error:
            detail = str(error)
        else:
            check()
            yield facts, image
            return
        raise ValueError(f'{github_error} Vendor AppImage inspection failed ({detail}).') from None


def vendor_latest(github_error):
    with vendor_artifact(github_error) as (facts, _):
        return facts


def download_vendor(selected, dest, github_error, *, timing=None):
    with vendor_artifact(github_error, _preparation_check, timing=timing) as (vendor, image):
        update_bytes(vendor['size'])
        verify_pin(vendor, selected['version'], selected['sha256'], selected['size'])
        # prepare() is the only production caller of download(). It creates the
        # extraction input beside the protected vendor probe under /var/tmp, so
        # the hard link preserves the verified inode on the same filesystem.
        os.link(image, dest)


def download(selected, dest):
    url = selected['url']
    if url == VENDOR:
        download_vendor(selected, dest, selected.get('github_failure') or 'GitHub metadata unavailable.')
        return
    timing = _ImageTime()
    try:
        source = _open_image(url, timing)
    except OSError as error:
        detail = f'HTTP {error.code}' if isinstance(error, HTTPError) else type(error).__name__
        if isinstance(error, HTTPError):
            error.close()
        if not selected.get('allow_vendor_fallback') or not source_unavailable(error):
            raise
        download_vendor(selected, dest, f'GitHub AppImage unavailable ({detail}).', timing=timing)
        return
    stage_download(source, url, selected, dest, timing=timing)


def stage_download(source, url, selected, dest, *, timing=None):
    stream_image(source, dest, selected['size'], timing=timing)
    size, digest = completed_image(dest)
    if size != selected['size'] or digest != selected['sha256']:
        raise ValueError(f'AppImage from {url} is {size} bytes, SHA-256 {digest}; expected '
                         f"{selected['size']} bytes, SHA-256 {selected['sha256']}.")


def checked_command(args, timeout=60):
    _effect_check(mutating=True)
    _run_checked(args, timeout=timeout)


def _current_stop_attempted() -> bool:
    """True when the current in-process transaction or recovery already dispatched a native stop."""
    import om_orca_window
    from om_orca_maintenance import WaitBudget, _WAIT_BUDGET

    ctx = _STOP_ATTEMPT.get()
    if isinstance(ctx, dict) and ctx.get('attempted') is True:
        return True
    grant = om_orca_window.lifecycle()
    if grant is not None and grant.crossed is True:
        return True
    for candidate in (_WAIT_BUDGET.get(), getattr(grant, 'wait_budget', None) if grant is not None else None):
        if isinstance(candidate, WaitBudget) and candidate.stop_started is True:
            return True
    return False


def _stop_attempted(j=None) -> bool:
    """True when this transaction (or its persisted journal) already dispatched or left stop ambiguous."""
    if isinstance(j, dict) and (j.get('stop_attempted') is True or j.get('stop_ambiguous') is True):
        return True
    return _current_stop_attempted()


def _record_stop_attempt() -> None:
    """Mark a native stop attempt in memory before invoking systemctl stop (no disk writes after final gate)."""
    ctx = _STOP_ATTEMPT.get()
    if not isinstance(ctx, dict):
        return
    ctx['attempted'] = True
    journal = ctx.get('journal')
    if isinstance(journal, dict):
        journal['stop_attempted'] = True


def _run_checked(args, timeout=60):
    # Never leak vendor output: it may contain profile data or pairing payloads.
    from om_orca_maintenance import pre_stop_budget
    budget = pre_stop_budget()
    if args == ['systemctl', 'stop', 'orca-serve.service']:
        if budget is not None:
            # Once PID 1 may have received the stop, use the existing lifecycle timeouts and rollback.
            budget.remaining()
            budget.stop_started = True
        _record_stop_attempt()
    rc, _ = _probe_capture(args, timeout=timeout)
    if rc:
        raise ValueError('Command failed: ' + pathlib.Path(args[0]).name)


def retire_rolled_back(selected, previous) -> str | None:
    """The release folder a rolled-back transaction promoted, set aside so the same version can be tried again.

    A rollback points `current` back at the previous release but leaves the folder it promoted, and prepare()
    never overwrites a release folder (2026-10-06: the retry of v1.4.221 stopped on exactly that). It is only
    moved when the last transaction selected this version and rolled back, and the folder is a real folder that
    `current` does not use; it stays beside the releases under a hidden name, never deleted."""
    final = ROOT / 'releases' / selected['version']
    if not (previous and previous.get('phase') == 'rolled-back'
            and (previous.get('selected') or {}).get('version') == selected['version']):
        return None
    if final.is_symlink() or not final.is_dir() or (ROOT / 'current').resolve() == final.resolve():
        return None
    retired = final.parent / ('.' + final.name + '.rolled-back-' + str(previous['id'])[:32])
    if retired.exists() or retired.is_symlink():
        raise ValueError('A rolled-back copy of ' + final.name + ' is already set aside; inspect it.')
    _effect_check(mutating=True)
    os.rename(final, retired)
    fsync_directory(final.parent)
    return str(retired)


def _preparation_check():
    from om_orca_maintenance import check_preparation
    from om_orca_window import lifecycle
    grant = lifecycle()
    if grant is None:
        import om_hold
        om_hold.assert_no_hold('orca.lifecycle')
    else:
        check_preparation(grant.store, grant.step['op'])


def prepare(selected, transaction_id):
    # Private staging only needs durable fences. The pre-stop gate checks native admission.
    _preparation_check()
    STAGING.mkdir(parents=True, exist_ok=True)
    if STAGING.is_symlink():
        raise ValueError('Installer staging must not be a symlink.')
    uid, gid = uidgid()
    os.chown(STAGING, uid, gid)
    STAGING.chmod(0o700)
    stage = pathlib.Path(tempfile.mkdtemp(prefix=transaction_id + '-', dir=STAGING))
    os.chown(stage, uid, gid)
    scratch = stage / 'home'
    # Keep the verified bytes in root's own directory until the owner has extracted them.
    _preparation_check()
    inputs = pathlib.Path(tempfile.mkdtemp(prefix='om-orca-input-', dir='/var/tmp'))
    try:
        image = inputs / 'orca-linux.AppImage'
        download(selected, image)
        _preparation_check()
        image.chmod(0o555)
        scratch.mkdir(mode=0o700)
        os.chown(scratch, uid, gid)
        inputs.chmod(0o711)
        _run_checked(as_owner(['env', '-i', 'PATH=/usr/bin:/bin', 'HOME=' + str(scratch),
                               'XDG_CONFIG_HOME=' + str(scratch / 'config'),
                               'XDG_CACHE_HOME=' + str(scratch / 'cache'),
                               'sh', '-c', 'cd "$1" && "$2" --appimage-extract', 'extract', str(stage), str(image)]), timeout=300)
    finally:
        shutil.rmtree(inputs)
    _preparation_check()
    extracted = stage / 'squashfs-root'
    validate_release(extracted, selected['version'], scratch)
    final = ROOT / 'releases' / selected['version']
    if final.exists() or final.is_symlink():
        raise ValueError('Target release directory already exists; inspect it, never overwrite it.')
    # Copy into root-owned storage before validation/probing and promotion.
    temporary = ROOT / 'releases' / ('.update-' + transaction_id)
    _preparation_check()
    shutil.copytree(extracted, temporary, symlinks=True)
    _preparation_check()
    for p in [temporary, *temporary.rglob('*')]:
        if p.is_symlink():
            if not p.resolve().is_relative_to(temporary.resolve()):
                raise ValueError('Extracted symlink escapes release directory.')
        elif p.is_file() or p.is_dir():
            mode = (p.stat().st_mode & 0o755) | (0o555 if p.is_dir() else 0o444)
            os.chown(p, 0, 0)
            p.chmod(mode)
        else:
            raise ValueError('Unexpected special file in release.')
    _preparation_check()
    validate_release(temporary, selected['version'], scratch)
    fsync_tree(temporary)
    shutil.rmtree(stage, ignore_errors=True)
    return temporary


def _live_processes(props) -> bool:
    """Under KillMode=process, True while any process holds Orca's profile database open (or inspection
    is incomplete). Under KillMode=mixed or unknown, True while the unit's cgroup tree holds any process."""
    if props.get('KillMode') == 'process':
        import om_orca_proc
        return om_orca_proc.database_open()
    import om_orca_window
    cg = props['ControlGroup']
    if not cg:
        return False
    try:
        return bool(om_orca_window.cgroup_pids(cg))
    except om_orca_window.Unknown:
        return True


def check_pre_stop_database_holders(props) -> None:
    """Before stopping under KillMode=process, refuse any foreign process holding profile-state.db open."""
    import om_orca_proc
    main_raw = str(props.get('MainPID', ''))
    if props.get('ActiveState') != 'active' or not main_raw.isdecimal() or int(main_raw) <= 1:
        raise ValueError('Cannot verify Orca main process before inspecting profile database holders.')
    main = int(main_raw)
    try:
        holders = om_orca_proc.open_database_holders()
    except om_orca_proc.Unknown as error:
        raise ValueError('Orca profile database holders could not be verified before stop: ' + str(error)) from None
    foreign = sorted(pid for pid in holders if not om_orca_proc.descends_from(pid, main))
    if foreign:
        raise ValueError('Foreign process(es) hold Orca profile database open before stop: '
                         + ', '.join(str(p) for p in foreign))


def stopped():
    props = service()
    if props['ActiveState'] != 'inactive' or props['MainPID'] != '0':
        raise ValueError('Orca did not stop cleanly.')
    if _live_processes(props):
        if props.get('KillMode') == 'process':
            raise ValueError('Orca profile database is still open by a live process, or OS cannot inspect all processes.')
        raise ValueError('Orca cgroup still contains live processes, or OS cannot read it completely.')


def _dev_lead_run() -> str | None:
    """Verified running os lead Run ID, or None when unavailable."""
    try:
        import om_admin_store as st
        from om_roles_thin import RUN, RoleRecords, placement
        lead = RoleRecords(st.Store()).get('lead', 'os', strict=True)
        if (isinstance(lead, dict) and lead.get('role') == 'lead' and lead.get('project') == 'os'
                and lead.get('state') == 'running' and not lead.get('pending') and not lead.get('exit_proof')
                and lead.get('worktree') == placement('lead', 'os')['worktree']
                and isinstance(lead.get('run'), str) and RUN.fullmatch(lead['run'])):
            return lead['run']
    except Exception:
        pass
    return None


def check_restore_guard(*, control_group=None) -> dict:
    """Verify post-update that Orca automatic restores stay paused and nativeChatResumeWorkOnRestart is off.

    Never rolls back an update: returns a structured check result so callers report loudly and mail the lead."""
    import om_orca_proc
    import om_orca_status_prune
    problems = []
    resume_setting = om_orca_status_prune.orca_resumes_work()
    if resume_setting is True:
        problems.append('nativeChatResumeWorkOnRestart is enabled in profile-state.db')
    elif resume_setting is None:
        problems.append('profile-state.db resume setting could not be read')

    daemons = {}
    daemon_dir = HOME / '.config/orca/daemon'
    cg = control_group
    if cg is None:
        try:
            cg = service().get('ControlGroup') or ''
        except Exception:
            cg = ''
    try:
        current_boot = boot_id()
    except Exception:
        current_boot = None
    try:
        pid_files = sorted(daemon_dir.glob('daemon-v*.pid'),
                           key=lambda p: int(m.group(1)) if (m := re.search(r'daemon-v(\d+)\.pid\Z', p.name)) else -1)
    except OSError as error:
        pid_files = []
        problems.append('Orca daemon folder could not be read (' + type(error).__name__ + ')')

    live_versions = []
    for pf in pid_files:
        m = re.fullmatch(r'daemon-v(\d+)\.pid', pf.name)
        if not m:
            continue
        label = 'daemon-v' + m.group(1)
        try:
            rec = json.loads(pf.read_text())
            pid = rec.get('pid')
            ticks = str(rec.get('linuxStartTicks') or '')
            rec_boot = rec.get('bootId')
            if (type(pid) is int and pid > 1 and ticks.isdecimal()
                    and (current_boot is None or rec_boot == current_boot)
                    and str(om_orca_proc._start(pid)) == ticks
                    and (not cg or om_orca_proc.in_orca_service_group(pid, cg))):
                live_versions.append(label)
        except Exception:
            continue
    for label in live_versions:
        marker = daemon_dir / (label + '.automatic-work-run.json')
        try:
            data = json.loads(marker.read_text())
            kind = (data.get('mode') or {}).get('kind') if isinstance(data, dict) else None
            daemons[label] = kind or 'unknown'
            if kind != 'paused':
                problems.append(label + ' automatic restores are not paused (mode=' + str(kind or 'missing') + ')')
        except Exception as error:
            daemons[label] = 'unreadable'
            problems.append(label + ' automatic-work-run.json could not be read (' + type(error).__name__ + ')')
    if not live_versions and not any('daemon folder' in p for p in problems):
        problems.append('no live Orca daemon pid file verified in ' + str(daemon_dir))
    return {'ok': not problems, 'resume_on_restart': resume_setting, 'daemons': daemons, 'problems': problems}


def notify_restore_guard(guard: dict, *, version_tag: str = '') -> bool:
    """Mail the os lead once when post-update restore guard is not ok. Never raises."""
    if not isinstance(guard, dict) or guard.get('ok') is not False:
        return False
    lead_run = _dev_lead_run()
    if not lead_run:
        return False
    detail = '; '.join(guard.get('problems') or ['unknown restore guard problem'])
    subject = 'Orca update ' + (version_tag or 'post-check') + ': Orca may start agents by itself'
    body = ('Orca update completed, but post-update restore guard found: ' + detail
            + '. Orca may start agents by itself; recovery\'s living-agent check remains the last word.')
    try:
        rc, _ = _probe_capture(as_owner([
            str(ROOT / 'current/resources/bin/orca-ide'), 'orchestration', 'send',
            '--environment', 'local', '--to', 'run:' + lead_run, '--type', 'handoff',
            '--subject', subject, '--body', body,
        ]), timeout=15)
        return rc == 0
    except Exception:
        return False


def stop():
    """Orca stopped, verified. A start that failed (the start guard refused, acceptance timed out) leaves the
    unit 'failed' with nothing running, which `systemctl stop` does not change: when no main process and no
    live process remain, its failed state is reset, so a rollback or recovery can go on (2026-10-06: a live
    update stayed rollback-failed on exactly this).

    The first stop of an update (its mark is used up here, so no later stop sees it) refuses an Orca that hung
    until systemd ended it by force: that is no clean stop. It refuses before the reset, which would clear the
    reason and belongs to the way back. The way back, the final stop and recovery accept a forced end, or a
    hanging new release could never be left (#212)."""
    import om_orca_window
    attempt = _STOP_ATTEMPT.get()
    first = isinstance(attempt, dict) and attempt.pop('first', False) is True
    drain = om_orca_window.drain_stop_port()
    grant = om_orca_window.lifecycle()
    # A rollback can find the replacement already down and still need to clear its failed state.
    effect = None
    if not (drain and grant is not None and grant.crossed and om_orca_window.service_state(service)[0] == 'down'):
        runner = _run_checked if drain else checked_command
        effect = om_orca_window.unit('stop', runner=runner, observe=service, timeout=90)
    props = service()
    if first and props['ActiveState'] == 'failed' and props.get('Result') == 'timeout':
        # `systemctl stop` itself reports success here.
        raise ValueError('Orca did not stop in time and systemd ended it by force; the update does not go on.')
    if props['ActiveState'] == 'failed' and props['MainPID'] == '0' and not _live_processes(props):
        checked_command(['systemctl', 'reset-failed', 'orca-serve.service'], timeout=30)
    stopped()
    if effect is not None:
        om_orca_window.prune_stopped_status(effect['window'])


def profile_paths():
    import om_orca
    active = om_orca.profile_path(None)
    # Orca's profile directory is distinct from codex-runtime-home and repositories.
    return [active.parent, om_orca.PROFILE_INDEX, HOME / '.orca',
            HOME / '.config/orca/orca-devices.json',
            HOME / '.config/orca/orca-e2ee-keypair.json',
            HOME / '.config/orca/orca-data.json']


def backup_profiles(j):
    _effect_check(mutating=True)
    base = STATE / j['id']
    base.mkdir(mode=0o700)
    records = []
    for i, source in enumerate(profile_paths()):
        native_path(source)
        before = inventory(source)
        target = base / str(i)
        if before:
            _effect_check(mutating=True)
            if source.is_dir():
                shutil.copytree(source, target)
            else:
                shutil.copy2(source, target)
            after = inventory(source)
            copied = inventory(target)
            if before != after or {k: v.get('sha256') for k, v in before.items()} != {k: v.get('sha256') for k, v in copied.items()}:
                raise ValueError('Profile changed or backup verification failed.')
            # Backup contents are root-owned behind a private root-owned parent.
        if before:
            fsync_tree(target)
        records.append({'path': str(source), 'backup': str(target), 'inventory': before})
    fsync_directory(base)
    j['profiles'] = records
    save(j, 'backed-up')


def replace_link(path, target):
    _effect_check(mutating=True)
    tmp = path.parent / ('.' + path.name + '.om-update-' + uuid.uuid4().hex)
    try:
        _effect_check(mutating=True)
        tmp.symlink_to(target)
        if path.is_relative_to(HOME):
            os.chown(tmp, *uidgid(), follow_symlinks=False)
        _effect_check(mutating=True)
        os.replace(tmp, path)
        fsync_directory(path.parent)
    finally:
        tmp.unlink(missing_ok=True)


def _note_lock(version):
    _effect_check()
    """The machine lock's Orca entry, after an accepted update or a finished rollback. 4.1.7 and earlier left it
    to the machine update, so Hermes's Orca updates never wrote it. Bookkeeping never fails an Orca transaction."""
    try:
        import om_machine_update
        om_machine_update.record_tool_version('orca', version)
    except (OSError, ValueError, TypeError):
        pass


def promote(j):
    _effect_check(mutating=True)
    save(j, 'promoting')
    staged = ROOT / 'releases' / ('.update-' + j['id'])
    target = ROOT / 'releases' / j['selected']['version']
    if j['staged'] != str(staged) or target.exists() or target.is_symlink():
        raise ValueError('Staged promotion destination is not fresh.')
    _effect_check(mutating=True)
    os.rename(staged, target)
    fsync_directory(target.parent)
    replace_link(ROOT / 'current', str(ROOT / 'releases' / j['selected']['version']))
    for path, target in launchers().items():
        replace_link(path, target)
    validate_release(ROOT / 'current', j['selected']['version'])
    atomic(ROOT / 'VERSION', j['selected']['version'] + '\n')
    fsync_directory(ROOT)
    save(j, 'promoted')


def health(expected, previous_invocation=None, *, running=False, allow_pending=False):
    """The pre-stop proof (`running=True`) uses live sources only: a long-running release's startup journal
    may have rotated away or become unreadable. Every post-start proof still needs its own readiness record,
    including a caller that supplies previous_invocation as well as running=True."""
    _effect_check()  # repeated probes consume no extra acceptance claim
    import om_orca
    state = installed()
    if state['version'] != expected or not state['runtime']:
        raise ValueError('Running version does not match expected release.')
    if previous_invocation and state['runtime']['invocation_id'] == previous_invocation:
        raise ValueError('Orca did not enter a new invocation.')
    ready = None
    if not running or previous_invocation:
        ready = om_orca.latest_ready()
        if not ready.get('runtimeId'):
            raise ValueError('Current-invocation readiness has no runtime identity.')
    rc, raw = _probe_capture(as_owner([str(ROOT / 'current/resources/bin/orca-ide'), 'status', '--json']), timeout=15)
    try:
        reply = json.loads(raw)
    except ValueError:
        raise ValueError('IPC returned no structured status.') from None
    if rc or not isinstance(reply, dict) or reply.get('ok', True) is False:
        raise ValueError('Orca IPC is not healthy.')
    if ready is not None:
        live = reply.get('result') if isinstance(reply.get('result'), dict) else {}
        live = live.get('runtime') if isinstance(live.get('runtime'), dict) else {}
        runtime = live.get('runtimeId')
        meta = reply.get('_meta') if isinstance(reply.get('_meta'), dict) else {}
        if (not isinstance(runtime, str) or not ORCA_RUNTIME_ID.fullmatch(runtime)
                or runtime != ready['runtimeId'] or runtime != meta.get('runtimeId')):
            raise ValueError('Current-invocation readiness disagrees with the live IPC runtime.')
    if ready is None:
        live = reply.get('result') if isinstance(reply.get('result'), dict) else {}
        live = live.get('runtime') if isinstance(live.get('runtime'), dict) else {}
        meta = reply.get('_meta') if isinstance(reply.get('_meta'), dict) else {}
        runtime = live.get('runtimeId')       # the bounded string id every native reader requires (om_core)
        if (reply.get('ok') is not True or not isinstance(runtime, str) or not ORCA_RUNTIME_ID.fullmatch(runtime)
                or runtime != meta.get('runtimeId')
                or live.get('reachable') is not True or 'v' + str(live.get('appVersion')) != expected):
            raise ValueError('Live IPC does not prove the running release (startup readiness may have rotated away).')
    rc, out = _probe_capture(['ss', '-H', '-lntp', 'sport = :6768'])
    pids = re.findall(r'pid=(\d+)', out)
    cg = service()['ControlGroup']
    if rc or not pids:
        raise ValueError('Cannot identify the TCP/6768 listener.')
    for pid in pids:
        rows = (pathlib.Path('/proc') / pid / 'cgroup').read_text().splitlines()
        if '0::' + cg not in rows:
            raise ValueError('TCP/6768 listener is not owned by Orca.')
    policy_snapshot(allow_pending=bool(running and not previous_invocation and allow_pending))
    props = service()
    if runtime_identity(pathlib.Path(state['release']), props) != state['runtime']:
        raise ValueError('Runtime changed during acceptance.')
    if running and props.get('KillMode') == 'process':
        check_pre_stop_database_holders(props)
    return {'server': 'PASS', 'runtime': state['runtime'], 'client_reconnect': 'NOT_TESTED', 'service': props}


def _prepare_policy(snapshot, allow_pending=False):
    """Compile/load policy under the live admission, before any window seal."""
    import om_orca
    _effect_check(mutating=True)
    assert_policy(snapshot, allow_pending)
    om_orca.reconcile(True, _pre_stop=True, _unattended=True)
    assert_policy(snapshot, allow_pending)


def start_and_validate(j, expected):
    import om_orca
    # The unit/drop-ins/ledger were prepared before the stop. Never call the
    # project-policy writer here, including when starting the prior release.
    assert_policy(j['policy'], j.get('allow_pending', False))
    if j.get('allow_pending') and om_orca.PENDING.exists():
        _effect_check(mutating=True)  # fixed factual marker, not project-policy content
        om_orca.PENDING.unlink(missing_ok=True)
    assert_policy(j['policy'])
    # orca-serve is Type=simple: its guard runs after systemctl start returns, so the authorization stays until
    # acceptance, and expires on its own START_WINDOW seconds after it was written if this controller dies.
    authorize_start(j)
    try:
        import om_orca_window
        om_orca_window.unit('start', runner=checked_command)
        prior = expected == j.get('previous')
        with contextlib.nullcontext() if prior else _effect('acceptance'):
            deadline = time.monotonic() + 60
            while True:
                try:
                    result = health(expected, j['old_invocation'])
                    om_orca.record_generation('update')
                    return result
                except (ValueError, OSError) as e:
                    if time.monotonic() >= deadline:
                        raise ValueError('Orca failed acceptance within 60 seconds: ' + failure_detail(e)) from None
                    time.sleep(2)
    finally:
        revoke_start()


#: Where a recovery keeps the failed state it replaces: CE's own state folder in the owner's home, on the same
#: filesystem as Orca's state, so the move stays one rename. 4.1.1 renamed it beside the original, and for ~/.orca
#: that was the home folder itself, which the workspace contract refuses (2026-10-06: ~/..orca.failed-update-*,
#: byte-identical to the backup, blocked every new worktree until the owner had it archived).
FAILED_STATE = '.local/state/om/orca-update'


def _unchanged_since_backup(p, before) -> bool:
    if p.is_symlink():
        return False
    try:
        return inventory(p) == before
    except (OSError, ValueError):
        return False


def failed_place(j, i, p) -> pathlib.Path:
    """A fresh name for path p's failed state under FAILED_STATE/<transaction>, made as the home's owner."""
    owner = HOME.stat()
    folder = HOME
    for part in (*pathlib.PurePath(FAILED_STATE).parts, j['id']):
        folder = folder / part
        try:
            folder.mkdir(mode=0o700)
            os.chown(folder, owner.st_uid, owner.st_gid)
        except FileExistsError:
            pass
    native_path(folder)
    if not folder.is_dir():
        raise ValueError('The failed-state folder is not a folder; refusing.')
    return folder / (str(i) + '-' + p.name.lstrip('.') + '.failed-update-' + uuid.uuid4().hex)


def restore_profiles(j):
    _effect_check(mutating=True)
    base = STATE / j['id']
    allowed = {str(HOME / p) for p in ('.orca', '.config/orca/orca-profile-index.json',
               '.config/orca/orca-devices.json', '.config/orca/orca-e2ee-keypair.json',
               '.config/orca/orca-data.json')}
    # The index can have been changed by the failed runtime; validate stored paths
    # structurally rather than selecting a different profile for restoration.
    profiles = HOME / '.config/orca/profiles'
    for i, record in enumerate(j.get('profiles', [])):
        p = pathlib.Path(record['path'])
        if str(p) not in allowed and p.parent != profiles:
            raise ValueError('Unexpected profile recovery path.')
        native_path(p.parent)
        backup = base / str(i)
        if record['backup'] != str(backup):
            raise ValueError('Unexpected backup recovery path.')
        before = record['inventory']
        if before:
            copied = inventory(backup)
            if {k: v.get('sha256') for k, v in before.items()} != {k: v.get('sha256') for k, v in copied.items()}:
                raise ValueError('Profile backup checksum mismatch; refusing restoration.')
        # Preserve failed state rather than deleting it. Repeated recovery is safe.
        if p.exists() or p.is_symlink():
            if before and _unchanged_since_backup(p, before):
                continue                 # the failed runtime left it as backed up: nothing to keep or restore
            destination = failed_place(j, i, p)
            _effect_check(mutating=True)
            os.rename(p, destination)
        if before:
            if before['.']['kind'] == 'directory':
                _effect_check(mutating=True)
                shutil.copytree(backup, p)
            else:
                _effect_check(mutating=True)
                shutil.copy2(backup, p)
            for rel, row in before.items():
                dest = p if rel == '.' else p / rel
                _effect_check(mutating=True)
                os.chown(dest, row['uid'], row['gid'])
                dest.chmod(row['mode'])
            if inventory(p) != before:
                raise ValueError('Restored profile does not match its backup.')
            fsync_tree(p)
        fsync_directory(p.parent)


def _bind_previous_journal(previous_journal) -> dict | None:
    """Bind the verified prior terminal journal file by id and SHA-256 so no-stop recovery can restore it."""
    if not isinstance(previous_journal, dict) or previous_journal.get('phase') not in TERMINAL:
        return None
    prev_id = previous_journal.get('id')
    if not isinstance(prev_id, str) or not re.fullmatch('[a-f0-9]{32}', prev_id):
        return None
    path = STATE / (prev_id + '.json')
    try:
        native_path(STATE)
        directory = STATE.stat()
        info = path.lstat()
        if (directory.st_uid != 0 or directory.st_mode & 0o077
                or not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077):
            return None
        return {'id': prev_id, 'sha256': digest_file(path)}
    except (OSError, ValueError):
        return None


def _verified_previous_journal(j) -> dict | None:
    """Read and verify the prior terminal journal bound in j['previous_journal'], if present and intact."""
    ref = j.get('previous_journal') if isinstance(j, dict) else None
    if not isinstance(ref, dict):
        return None
    prev_id, prev_sha = ref.get('id'), ref.get('sha256')
    if (not isinstance(prev_id, str) or not re.fullmatch('[a-f0-9]{32}', prev_id)
            or not isinstance(prev_sha, str) or not re.fullmatch('[a-f0-9]{64}', prev_sha)):
        return None
    path = STATE / (prev_id + '.json')
    try:
        native_path(STATE)
        directory = STATE.stat()
        info = path.lstat()
        if (directory.st_uid != 0 or directory.st_mode & 0o077
                or not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077):
            return None
        if digest_file(path) != prev_sha:
            return None
        doc = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if (not isinstance(doc, dict) or doc.get('schema_version') != 1
            or doc.get('id') != prev_id or doc.get('phase') not in TERMINAL):
        return None
    expected_prev = j.get('previous')
    if doc['phase'] == 'accepted':
        selected = doc.get('selected')
        if not isinstance(selected, dict) or selected.get('version') != expected_prev:
            return None
    elif doc.get('previous') != expected_prev:
        return None
    return doc


def _no_stop_active(j) -> dict | None:
    """Return live health on j['previous'] only when positive proof shows Orca never stopped or promoted."""
    if not isinstance(j, dict) or j.get('schema_version') != 1:
        return None
    tx_id = j.get('id')
    if not isinstance(tx_id, str) or not re.fullmatch('[a-f0-9]{32}', tx_id):
        return None
    if j.get('phase') not in _NO_STOP_PHASES:
        return None
    profiles = j.get('profiles')
    if not isinstance(profiles, list) or len(profiles) != 0:
        return None
    if _stop_attempted(j):
        return None
    old_inv = j.get('old_invocation')
    prev = j.get('previous')
    recorded_launchers = j.get('launchers')
    selected = j.get('selected')
    if (not isinstance(old_inv, str) or not old_inv
            or not isinstance(prev, str)
            or not isinstance(recorded_launchers, dict)
            or not isinstance(selected, dict)
            or not isinstance(selected.get('version'), str)):
        return None
    try:
        prev = version(prev)
        selected_ver = version(selected['version'])
    except ValueError:
        return None
    try:
        svc = service()
        if (svc.get('ActiveState') != 'active' or svc.get('InvocationID') != old_inv
                or not str(svc.get('MainPID', '')).isdecimal() or int(svc['MainPID']) <= 1):
            return None
        prev_dir = ROOT / 'releases' / prev
        if prev_dir.is_symlink() or not prev_dir.is_dir():
            return None
        if (ROOT / 'current').resolve(strict=True) != prev_dir.resolve(strict=True):
            return None
        if (ROOT / 'VERSION').read_text().strip() != prev:
            return None
        known_launchers = launchers()
        if {pathlib.Path(path) for path in recorded_launchers} != set(known_launchers):
            return None
        for path, target in recorded_launchers.items():
            p = pathlib.Path(path)
            if os.readlink(p) != target:
                return None
        if selected_ver != prev:
            target_dir = ROOT / 'releases' / selected_ver
            if target_dir.exists() or target_dir.is_symlink():
                return None
        result = health(prev, running=True, **({'allow_pending': True} if j.get('allow_pending') else {}))
        if _stop_attempted(j):
            return None
        runtime = result.get('runtime') if isinstance(result, dict) else None
        if not isinstance(runtime, dict) or runtime.get('invocation_id') != old_inv:
            return None
        svc_after = service()
        if svc_after.get('ActiveState') != 'active' or svc_after.get('InvocationID') != old_inv:
            return None
        return result
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _settle_no_stop(j, health_result) -> dict:
    """Settle a proven no-stop journal to terminal 'not-stopped' without stopping or restarting Orca."""
    _effect_check()
    staged_val = j.get('staged')
    tx_id = j.get('id')
    if isinstance(staged_val, str) and isinstance(tx_id, str) and re.fullmatch('[a-f0-9]{32}', tx_id):
        expected_staged = ROOT / 'releases' / ('.update-' + tx_id)
        staged_path = pathlib.Path(staged_val)
        if staged_path == expected_staged and not staged_path.is_symlink() and staged_path.is_dir():
            shutil.rmtree(staged_path, ignore_errors=True)
    j['rollback'] = dict(health_result, action='no-stop-noop')
    ctx = _STOP_ATTEMPT.get()
    prev_doc = _verified_previous_journal(j)
    if prev_doc is None and 'previous_journal' not in j and isinstance(ctx, dict):
        cand = ctx.get('previous')
        if isinstance(cand, dict) and cand.get('phase') in TERMINAL:
            prev_doc = cand
    if prev_doc is not None:
        _write_journal(j, 'not-stopped', write=atomic, previous=prev_doc)
    else:
        save(j, 'not-stopped')
    return {'action': 'no-stop-settled', 'version': j['previous'], **health_result}


def rollback(j, window=None):
    import om_orca_window
    no_stop = _no_stop_active(j)
    if no_stop is not None:
        return _settle_no_stop(j, no_stop)
    if j.get('phase') not in _NO_STOP_PHASES:
        j['stop_ambiguous'] = True
    with _effect('rollback'):
        save(j, 'rolling-back')
        stop()
    with _effect('prior-release-restore'):
        restore_profiles(j)
        previous = ROOT / 'releases' / version(j['previous'])
        validate_release(previous, j['previous'])
        replace_link(ROOT / 'current', str(previous))
        for path, target in j['launchers'].items():
            if pathlib.Path(path) not in launchers():
                raise ValueError('Unexpected launcher in recovery journal.')
            replace_link(pathlib.Path(path), target)
        atomic(ROOT / 'VERSION', j['previous'] + '\n')
        fsync_directory(ROOT)
        result = start_and_validate(j, j['previous'])
        om_orca_window.after_ready(window)
        om_orca_window.ready_owed()
        j['rollback'] = result
        save(j, 'rolled-back')
        _note_lock(j['previous'])
        return result


def _owner_drained(message, command, effect):
    """The owner's DRAINED for one host step, and the Orca window it authorizes (om_orca_window): a
    (drained, window) pair for _transact and _recover. The window is read immediately before the stop."""
    import om_orca_window
    authority = {}

    def drained():
        confirm(message, 'DRAINED')
        authority['owner'] = om_orca_window.owner_drained(command)

    def window():
        if command == 'host update apply':
            return om_orca_window.host_update_step(authority.get('owner'), 'restart', effect)
        return om_orca_window.step(authority.get('owner'), 'restart', om_orca_window.command_id(), effect)
    return drained, window


def recover():
    owner_admin()
    import om_hold
    om_hold.assert_no_hold('orca.update.recover')
    drained, window = _owner_drained('Recovery stops Orca. Confirm all jobs and terminals are drained.',
                                     'host orca update-recover apply', 'host.orca.update-recover')
    return _recover(drained, window)


def recover_governed(gate):
    """Recovery uses this CURRENT operation's admission at every actual stop."""
    governed_admin()
    import om_hold
    om_hold.assert_no_hold('orca.update.recover')
    return _recover(gate, getattr(gate, '__dict__', {}).get('window', gate))


def _recover(drained, window=None):
    import om_orca_resume
    import om_orca_window
    with om_orca_resume.batch(), om_orca_window.control(window) as boundary:
        return _recover_transaction(drained, boundary)


def _recover_transaction(drained, boundary):
    from om_admin_exec import StepError
    from om_orca_maintenance import Busy, WaitExpired, pre_stop_budget
    import om_orca_window
    with management(), transaction_access():
        import om_hold
        om_hold.assert_no_hold('orca.update.recover')
        j = read_journal()
        if not j:
            public = public_state()
            if public and public.get('phase') not in TERMINAL:
                raise ValueError('Interrupted status exists but its protected journal is missing; manual diagnosis required.')
            return {'action': 'no-recovery-needed'}
        if j['phase'] in TERMINAL:
            # Repair only a public summary torn after the private terminal commit.
            save(j, j['phase'])
            return {'action': 'no-recovery-needed'}
        no_stop = _no_stop_active(j)
        if no_stop is not None:
            return _settle_no_stop(j, no_stop)
        if j.get('phase') not in _NO_STOP_PHASES:
            # Preserve stop uncertainty from ambiguous/post-stop phases across rollback-failed retries.
            j['stop_ambiguous'] = True
        getattr(drained, '__dict__', {}).get('check', drained)()
        _prepare_policy(j['policy'], j.get('allow_pending', False))
        budget = pre_stop_budget()
        grant = om_orca_window.lifecycle()
        token = _STOP_ATTEMPT.set({'journal': j, 'attempted': False, 'previous': None})
        try:
            result = rollback(j)
            if not (isinstance(result, dict) and result.get('action') == 'no-stop-settled'):
                for handle in boundary['windows']:
                    om_orca_window.after_ready(handle)
            return result
        except Exception as e:
            pre_stop_codes = _DRAIN_AUTHORITY_PRE_STOP_CODES if om_orca_window.drain_stop_port() else _DRAIN_PRE_STOP_CODES
            if (budget is not None and not _current_stop_attempted()
                    and (isinstance(e, (Busy, WaitExpired))
                         or (isinstance(e, StepError) and e.code in pre_stop_codes))):
                raise
            if budget is None or _current_stop_attempted():
                try:
                    with _effect('final-stop'):
                        stop()
                except Exception:
                    pass
            j['rollback_error'] = failure_detail(e)
            record_failure(j, 'rollback-failed')
            import om_orca_resume
            om_orca_resume.hold_owed('recovery_failed')
            raise ValueError('Recovery failed; inspect protected transaction evidence. Service stop was attempted.') from None
        finally:
            _STOP_ATTEMPT.reset(token)


def apply(command='host orca update apply'):
    owner_admin()
    import om_hold
    om_hold.assert_no_hold('orca.update.apply')
    drained, window = _owner_drained('Updating stops Orca. Confirm all jobs and terminals are drained.', command,
                                     'host.orca.update')
    return _transact(plan, drained, window=window)


def apply_governed(target, gate, window=None):
    """The same transaction for a CE maintenance operation: an explicit target, staged policy activated
    by this start, and the operation's drain gate (re-checked at the stop) instead of a typed word.
    `window` reads the operation's Orca window immediately before the stop."""
    governed_admin()
    import om_hold
    om_hold.assert_no_hold('orca.update.apply')
    return _transact(lambda: plan(allow_pending=True, selected=select(target)), gate, allow_pending=True,
                     window=window or getattr(gate, '__dict__', {}).get('window', gate))


def _transact(make_report, drained, allow_pending=False, window=None):
    import om_orca_resume
    import om_orca_window
    vendor = (governed_vendor_source(_preparation_check) if _GOVERNED_VENDOR.get() is None
              else contextlib.nullcontext())
    with update_progress('Orca') as progress, vendor, om_orca_resume.batch(), om_orca_window.control(window) as boundary:
        result = _transaction(make_report, drained, allow_pending, boundary)
        if result.get('action') == 'current':
            progress['result'] = 'current'
        return result


def _transaction(make_report, drained, allow_pending, boundary):
    from om_admin_exec import StepError
    from om_orca_maintenance import Busy, WaitExpired, pre_stop_budget
    with management(), transaction_access():
        import om_hold
        om_hold.assert_no_hold('orca.update.apply')
        previous_journal = read_journal()
        if previous_journal and previous_journal['phase'] not in TERMINAL:
            raise ValueError('Interrupted transaction exists; use omctl host orca update-recover apply.')
        report = make_report()
        if report['action'] == 'blocked':
            raise ValueError(report['detail'] or 'Current runtime is not healthy.')
        if report['action'] == 'current':
            health(report['current']['version'], running=True, **({'allow_pending': True} if allow_pending else {}))
            return report
        current = report['current']
        if not current['runtime']:
            raise ValueError('A healthy running previous release is required for automatic rollback.')
        policy = policy_snapshot(allow_pending)
        pre_health = health(current['version'], running=True, **({'allow_pending': True} if allow_pending else {}))
        profile_paths()                  # an unknown profile choice refuses here, before staging or the stop
        # All mutations up to the drain check are additive staging; running work survives.
        transaction_id = uuid.uuid4().hex
        retired = retire_rolled_back(report['latest'], previous_journal)
        staged = prepare(report['latest'], transaction_id)
        try:
            getattr(drained, '__dict__', {}).get('check', drained)()
        except BaseException:
            shutil.rmtree(staged, ignore_errors=True)      # nothing was stopped; leave no staged copy behind
            raise
        if installed() != current:
            raise ValueError('Installed/runtime state changed during staging.')
        assert_policy(policy, allow_pending)
        _prepare_policy(policy, allow_pending)
        pre_props = pre_health.get('service') if isinstance(pre_health, dict) else None
        running_km = None
        agents_survive = None
        if isinstance(pre_props, dict):
            import om_orca
            running_km = om_orca.running_kill_mode(facts=pre_props)
            agents_survive = running_km == 'process'
            if pre_props.get('KillMode') == 'process':
                try:
                    check_pre_stop_database_holders(pre_props)
                except BaseException:
                    shutil.rmtree(staged, ignore_errors=True)
                    raise
        j = {'schema_version': 1, 'id': transaction_id, 'selected': report['latest'],
             'staged': str(staged), 'previous': current['version'], 'old_invocation': current['runtime']['invocation_id'],
             'policy': policy, 'profiles': [], 'allow_pending': allow_pending,
             'launchers': {str(p): os.readlink(p) for p in launchers()}, 'retired_release': retired}
        if running_km is not None:
            j.update(running_kill_mode=running_km, agents_survive=agents_survive)
        prev_ref = _bind_previous_journal(previous_journal)
        if prev_ref is not None:
            j['previous_journal'] = prev_ref
        import om_orca_window
        # The final read before the stop: an owner-authorized window records what this stop ends.
        budget = pre_stop_budget()
        saved = False
        token = _STOP_ATTEMPT.set({'journal': j, 'attempted': False, 'previous': previous_journal, 'first': True})
        try:
            save(j, 'stopping')
            saved = True
            stop()
            with _effect('start'):
                backup_profiles(j)
                promote(j)
                result = start_and_validate(j, report['latest']['version'])
            for handle in boundary['windows']:
                om_orca_window.after_ready(handle)
            om_orca_window.ready_owed()
            j['acceptance'] = result
            save(j, 'accepted')
            _note_lock(report['latest']['version'])
        except (Exception, KeyboardInterrupt) as e:
            pre_stop_codes = _DRAIN_AUTHORITY_PRE_STOP_CODES if om_orca_window.drain_stop_port() else _DRAIN_PRE_STOP_CODES
            if (budget is not None and not _current_stop_attempted()
                    and (isinstance(e, (Busy, WaitExpired))
                         or (isinstance(e, StepError) and e.code in pre_stop_codes))):
                # No native stop was attempted by this transaction. Only settle its provisional
                # journal under the updater lock, without redeeming the sealed lifecycle grant.
                if j.get('phase') == 'stopping':
                    try:
                        _write_journal(j, 'not-stopped', write=_native_atomic, previous=previous_journal)
                    except (Exception, KeyboardInterrupt) as error:
                        raise StepError('journal_unsettled', 'OS could not settle the Orca update journal. '
                                        + failure_detail(error)) from None
                shutil.rmtree(staged, ignore_errors=True)
                raise
            if not saved:
                raise
            j['update_error'] = failure_detail(e)
            record_failure(j, 'update-failed')
            try:
                rb = rollback(j)
                if not (isinstance(rb, dict) and rb.get('action') == 'no-stop-settled'):
                    for handle in boundary['windows']:
                        om_orca_window.after_ready(handle)     # final readiness is the restored release
            except (Exception, KeyboardInterrupt) as rollback_error:
                j['rollback_error'] = failure_detail(rollback_error)
                if budget is None or _current_stop_attempted():
                    try:
                        with _effect('final-stop'):
                            stop()
                    except Exception:
                        pass
                record_failure(j, 'rollback-failed')
                import om_orca_resume
                om_orca_resume.hold_owed('rollback_failed')
                raise ValueError('Update and rollback failed; protected transaction evidence retained. Service stop was attempted.') from None
            if isinstance(rb, dict) and rb.get('action') == 'no-stop-settled':
                raise ValueError('Update failed before stopping Orca; previous release still running. Transaction evidence retained.') from None
            raise ValueError('Update failed; previous release restored and validated. Transaction evidence retained.') from None
        finally:
            _STOP_ATTEMPT.reset(token)
        # Cleanup is outside the rollback boundary: even its report write can fail.
        retention = {'kept': [], 'removed': [], 'would_remove': [], 'blocked': [], 'bytes_removed': 0}
        try:
            from om_retention import prune_orca_after_update
            retention = prune_orca_after_update()
            j['retention'] = retention
            save(j, 'accepted')
        except (Exception, KeyboardInterrupt) as error:
            retention.setdefault('blocked', []).append({'path': str(ROOT / 'releases'),
                                                        'reason': 'Retention/report held: ' + type(error).__name__})
        out = {'action': 'updated', 'previous': current['version'], 'version': report['latest']['version'],
               **result, 'retention': retention}
        if running_km is not None:
            out.update(running_kill_mode=running_km, agents_survive=agents_survive)
        post_props = result.get('service') if isinstance(result, dict) else None
        if isinstance(post_props, dict):
            try:
                restore_guard = check_restore_guard(control_group=post_props.get('ControlGroup') or '')
                if restore_guard.get('ok') is False:
                    restore_guard['lead_mailed'] = notify_restore_guard(
                        restore_guard, version_tag=report['latest']['version'])
                j['restore_guard'] = restore_guard
                save(j, 'accepted')
            except (Exception, KeyboardInterrupt) as error:
                restore_guard = {'ok': False, 'problems': ['Restore guard check failed: ' + type(error).__name__]}
            out['restore_guard'] = restore_guard
        return out


def dispatch(action, do_apply=False, json_output=False):
    with contextlib.redirect_stdout(sys.stderr) if json_output else contextlib.nullcontext():
        if action == 'update-recover':
            result = recover() if do_apply else {'action': 'recovery-plan', 'detail': 'End the command with apply in an owner admin shell; recovery requires DRAINED.'}
        else:
            result = apply() if do_apply else plan()
    if json_output:
        print(json.dumps(result, indent=2))
    else:
        if result['action'] == 'updated':
            echo('Orca ' + result['previous'] + ' -> ' + result['version'] + '; server acceptance PASS.')
            if result.get('agents_survive') is True:
                echo('Agents kept running across the Orca update (KillMode=process).')
            elif result.get('agents_survive') is False:
                echo('Running Orca still used the old KillMode (' + str(result.get('running_kill_mode') or 'mixed')
                     + '); live agents stopped and were brought back. Agents survive updates starting after this restart.')
            guard = result.get('restore_guard') or {}
            if guard.get('ok') is False:
                echo('WARNING: Orca may start agents by itself — ' + '; '.join(guard.get('problems') or ['restore pause unverified']) + '.')
            echo('Client reconnect: NOT_TESTED. Keep real reconnect evidence before reviewing a rebuild pin change.')
            if 'retention' in result:
                echo('Retention: ' + json.dumps(result['retention'], sort_keys=True))
        elif 'latest' in result:
            observed = result.get('observed_versions', {})
            echo('Installed CLI: ' + (observed.get('cli') or 'NOT_TESTED'))
            runtime = (result.get('current') or {}).get('runtime')
            echo('Running server: ' + (runtime['version'] if runtime else 'NOT_TESTED'))
            echo('Rebuild pin: ' + result['rebuild_pin'])
            echo('Latest stable: ' + result['latest']['version'])
            echo('Action: ' + result['action'])
            if result.get('detail'):
                echo(result['detail'])
            if result['action'] == 'update':
                import om_orca
                km = om_orca.running_kill_mode()
                if km == 'process':
                    echo('Running Orca uses KillMode=process: live agents keep running across this update.')
                else:
                    echo('Running Orca still uses the old KillMode (' + str(km or 'mixed')
                         + '): this update stops live agents and brings them back. Agents survive updates starting after this restart.')
                echo('Run sudo omctl host orca update apply from an owner admin shell; requires DRAINED.')
        else:
            print(json.dumps(result, indent=2))
    return 2 if result.get('action') == 'blocked' else 0
