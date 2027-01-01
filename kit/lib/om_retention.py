"""Bounded retention at accepted update and successful paired-verifier boundaries.

Safety primitives reused from orca/pes-191-retention (dc02b0f); no Pod or cleanup-engine readers.
Unknown observations keep resources.
"""
from __future__ import annotations

import datetime
import errno
import fcntl
import hashlib
import json
import os
import pathlib
import pwd
import re
import shutil
import stat
import subprocess
import time
from contextlib import ExitStack, contextmanager, nullcontext

VERIFY_BASE = pathlib.Path('/home/.om-verify')
PROC = pathlib.Path('/proc')
SERVE_WRAPPER = pathlib.Path('/usr/local/lib/om/bin/orca-serve-start')
ROOT_UID = 0
VERIFY_LOCK = '.retention.lock'
ROOT_NAME = re.compile(r'repro-([0-9a-f]{12})-(dev|edge)-[A-Za-z0-9_-]+\Z')
SCAN_LIMIT = 2_000_000

#: Hard deny-list relative to user HOME: daily hygiene NEVER touches these trees.
PROTECTED_USER_ROOTS = (
    'evidence',
    'archive',
    '.config/orca',
    '.config/Orca',
    '.local/state/pod',
    'worktrees',
    'dev',
)
#: Explicit allow-list of named dead/one-off cache subdirs under ~/.cache/.
NAMED_ONE_OFF_CACHES = (
    'om/tmp',
    'om/downloads',
    'om/one-off',
    'pip/http-v2',
    'typescript',
)
#: Default retention bounds (FB-14, #1269).
INSTALLER_KEEP_PER_TOOL = 2
ROLLBACK_KEEP_NEWEST = 1
ROLLBACK_MIN_AGE_NS = 0
PACCACHE_KEEP_VERSIONS = 2
TMP_MAX_AGE_S = 24 * 3600
CLAUDE_SCRATCH_IDLE_S = 3600    # an ended Claude session's scratch goes this long after its last change (#1281)
NODE_COMPILE_CACHE_MAX_BYTES = 512 * 1024 * 1024
NODE_COMPILE_CACHE_MAX_FILES = 20_000  # /tmp has 1,048,576 file slots and can run out of them first (#1281)
ONE_OFF_CACHE_MAX_AGE_S = 7 * 86400
WEEKLY_CACHE_INTERVAL_S = 7 * 86400
WEEKLY_CACHE_STATE_REL = '.local/state/om/cache-hygiene.json'
GATE_LOCK_DEFAULT = pathlib.Path('/tmp/om-full-gate.lock')
TRANSCRIPT_MAX_AGE_S = 30 * 86400
_CLOSED_OBJECTIVE_STATES = frozenset({'closed', 'done', 'dropped', 'retired', 'cancelled', 'canceled', 'completed'})
_TMP_PROTECTED_PREFIXES = (
    '.',
    'claude-',
    'codex-',
    'cc-socks',
    'cc-daemon-',
    'ssh-',
    'tmux-',
)
_VALIDATION_CACHE_RE = re.compile(r'.+-validation[.-].+\Z')
_PLAYWRIGHT_BROWSER_RE = re.compile(r'[A-Za-z0-9_]+-[0-9]+\Z')


def _report():
    return {'kept': [], 'removed': [], 'would_remove': [], 'blocked': [], 'bytes_removed': 0}


def _block(report, path, reason):
    report['blocked'].append({'path': str(path), 'reason': reason})
    return report


def report_text(report):
    lines = ['Retention: ' + str(report['bytes_removed']) + ' allocated bytes removed.']
    for kind in ('removed', 'would_remove', 'kept', 'blocked'):
        for row in report[kind]:
            lines.append('- ' + kind.replace('_', ' ') + ': ' + row['path'] + ' ('
                         + str(row.get('bytes', 'unknown')) + ' allocated bytes); ' + row.get('reason', ''))
    return '\n'.join(lines)


def status():
    import om_orca_update
    try:
        last = (om_orca_update.public_state() or {}).get('retention')
    except Exception:
        last = {'state': 'unavailable'}
    return {'orca': 'running and one older after a verified update; dependencies kept',
            'test_roots': 'newest finished per role after successful verify all; uncertain/in-use roots kept',
            'last_orca_update': last}


def _safe_directory(path, *, private=False):
    path = pathlib.Path(path)
    # Validate ancestry from the root before looking up an entry through it.
    for parent in reversed(path.parents):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != ROOT_UID or info.st_mode & 0o022:
            raise ValueError('Retention path has an unsafe directory or ancestor.')
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != ROOT_UID
            or info.st_mode & (0o077 if private else 0o022)):
        raise ValueError('Retention storage is not a protected root directory.')
    return info


def _mounts():
    """A failed or malformed mount read never means there are no mounts."""
    points, records = set(), []
    for line in pathlib.Path('/proc/self/mountinfo').read_text().splitlines():
        fields = line.split()
        if len(fields) < 10 or '-' not in fields:
            raise ValueError('Mount inventory is incomplete.')
        decode = lambda value: re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), value)
        root, point = decode(fields[3]), decode(fields[4])
        points.add(point)
        records.append((fields[2], root, point))
    if '/' not in points:
        raise ValueError('Mount inventory has no root filesystem.')
    # A bind mounted elsewhere still holds its source tree. Derive source
    # aliases from this namespace's full-filesystem mounts as well as targets.
    for device, root, point in records:
        if root != '/':
            for base_device, base_root, base_point in records:
                if device == base_device and base_root == '/':
                    points.add(str(pathlib.Path(base_point) / root.lstrip('/')))
    return points


def _overlaps(path, paths):
    text = str(path)
    return any(isinstance(p, str) and (p == text or p.startswith(text + '/')) for p in paths)


def _xattrs(path):
    try:
        return tuple((n, os.getxattr(path, n, follow_symlinks=False)) for n in sorted(os.listxattr(path, follow_symlinks=False)))
    except OSError as error:
        if error.errno in (errno.EOPNOTSUPP, errno.ENOTSUP):
            return ()
        raise


def _tree(path, identities=None, *, protected=False, details=None, multi_identities=None, parent_dev=None):
    """No-follow metadata fingerprint and allocated size, on one filesystem."""
    digest, count, seen, multi, multi_paths = hashlib.sha256(), 0, {}, {}, {}
    root_info = path.lstat()
    if details is not None and (stat.S_ISLNK(root_info.st_mode) or (parent_dev is not None and root_info.st_dev != parent_dev)):
        raise ValueError('Candidate root is a symlink or crosses a filesystem.')
    stack = [path]
    while stack:
        item = stack.pop()
        info = root_info if item == path and not count else item.lstat()
        count += 1
        if count > SCAN_LIMIT or info.st_dev != root_info.st_dev:
            raise ValueError('Tree inspection is incomplete or crosses a filesystem.')
        ordinary = stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)
        if not (ordinary or (not protected and (stat.S_ISSOCK(info.st_mode) or stat.S_ISFIFO(info.st_mode)))):
            raise ValueError('Tree contains a special file.')
        if protected and (info.st_uid != ROOT_UID or (not stat.S_ISLNK(info.st_mode) and info.st_mode & 0o022)):
            raise ValueError('Orca tree contains owner-writable or unclassified material.')
        identity = (info.st_dev, info.st_ino)
        is_multi = details is not None and not stat.S_ISDIR(info.st_mode) and (info.st_nlink > 1 or identity in (multi_identities or ()))
        row = ((str(item.relative_to(path)), info.st_dev, info.st_ino, info.st_mode,
                info.st_uid, info.st_gid, info.st_size, info.st_mtime_ns)
               + ((_xattrs(item),) if details is not None else ())
               + (('M',) if is_multi else (info.st_ctime_ns, info.st_nlink)))
        if is_multi:
            multi[identity] = (info.st_nlink, info.st_ctime_ns)
            multi_paths.setdefault(identity, item)
        digest.update(repr(row).encode('utf-8', 'surrogateescape'))
        previous = seen.get(identity)
        if details is not None and previous and (previous[0].st_nlink, previous[0].st_ctime_ns) != (info.st_nlink, info.st_ctime_ns):
            raise ValueError('Tree inode metadata changed during inspection.')
        seen[identity] = (info, (previous[1] + 1) if previous else 1)
        if stat.S_ISDIR(info.st_mode):
            stack.extend(sorted(item.iterdir(), reverse=True))
    if identities is not None:
        identities.update(seen)
    if details is not None:
        details.update(multi=multi, multi_paths=multi_paths, root_ident=(root_info.st_dev, root_info.st_ino),
                       ext_links={k: n for k, (st, n) in seen.items() if not stat.S_ISDIR(st.st_mode) and st.st_nlink > n})
    # External hardlinks keep their allocation: never count those bytes as freed.
    size = sum(info.st_blocks * 512 for info, links in seen.values()
               if stat.S_ISDIR(info.st_mode) or links == info.st_nlink)
    return digest.hexdigest(), size


PF_KTHREAD = 0x00200000


def _process_exited(process, start_ticks=None):
    try:
        after = (process / 'stat').read_text().rsplit(')', 1)[1].split()
    except FileNotFoundError:
        return True
    except (OSError, IndexError):
        return False
    return len(after) >= 20 and after[0] in ('Z', 'X', 'x') and (start_ticks is None or after[19] == start_ticks)


def _process_paths():
    """Kernel paths and device/inode identities, plus exact Orca release roots in live environ/cmdline."""
    import om_orca_update as updater
    orca_releases = str(updater.ROOT / 'releases').rstrip('/')
    orca_release_re = re.compile(re.escape(orca_releases.encode()) + rb'/v[0-9]+(?:\.[0-9]+)+(?=/|:|\x00|$)')
    paths, networks = set(), set()
    for process in PROC.iterdir():
        if not process.name.isdigit():
            continue
        start_ticks = None
        try:
            stamp = (process / 'stat').read_text().rsplit(')', 1)[1].split()
            if stamp[0] in ('Z', 'X', 'x'):
                continue
            start_ticks = stamp[19]
            kthread = bool(int(stamp[6]) & PF_KTHREAD)
            network = (process / 'ns/net').stat().st_ino
            if network not in networks:
                sockets = (process / 'net/unix').read_text().splitlines()
                if not sockets or not sockets[0].startswith('Num'):
                    raise ValueError('Socket dependency inventory is incomplete.')
                for line in sockets[1:]:
                    fields = line.split(None, 7)
                    if len(fields) < 7:
                        raise ValueError('Socket dependency inventory is incomplete.')
                    if len(fields) == 8 and fields[7].startswith('/'):
                        paths.update((fields[7], str(pathlib.Path(fields[7]).resolve())))
                networks.add(network)
            links = [process / p for p in ('cwd', 'root', 'exe')]
            links.extend((process / 'fd').iterdir())
            for link in links:
                try:
                    paths.add(os.readlink(link).removesuffix(' (deleted)'))
                    info = link.stat()
                    paths.add((info.st_dev, info.st_ino))
                except FileNotFoundError:
                    continue
            for line in (process / 'maps').read_text().splitlines():
                fields = line.split(None, 5)
                if len(fields) == 6 and fields[5].startswith('/'):
                    paths.add(fields[5].removesuffix(' (deleted)'))
                    major, minor = fields[3].split(':')
                    paths.add((os.makedev(int(major, 16), int(minor, 16)), int(fields[4])))
            for blob_name in ('environ', 'cmdline'):
                try:
                    raw = (process / blob_name).read_bytes()
                except FileNotFoundError:
                    continue
                except ProcessLookupError:
                    if kthread and blob_name == 'environ':
                        continue
                    raise
                for match in orca_release_re.finditer(raw):
                    paths.add(match.group(0).decode('ascii'))
            after = (process / 'stat').read_text().rsplit(')', 1)[1].split()
            if after[19] != start_ticks or bool(int(after[6]) & PF_KTHREAD) != kthread:
                raise ValueError('A process changed identity during dependency inspection.')
        except FileNotFoundError:
            continue  # The process exited; this is not an unreadable live process.
        except ProcessLookupError:
            if _process_exited(process, start_ticks):
                continue
            raise ValueError('Live process dependencies are unreadable.') from None
        except PermissionError:
            raise ValueError('Live process dependencies are unreadable.') from None
    return paths


def _read_json(path, *, with_stat=False):
    _safe_directory(path.parent)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != ROOT_UID or info.st_mode & 0o022 or info.st_nlink != 1:
            raise ValueError('Unsafe retention metadata.')
        raw = os.read(fd, 2 * 1024**2 + 1)
        if len(raw) > 2 * 1024**2:
            raise ValueError('Oversized retention metadata.')
        data = json.loads(raw)
        return (data, info) if with_stat else data
    finally:
        os.close(fd)


def _verify_lock(fd):
    info = os.fstat(fd)
    path = VERIFY_BASE / VERIFY_LOCK
    if (not os.path.samestat(info, path.lstat()) or not stat.S_ISREG(info.st_mode)
            or info.st_uid != ROOT_UID or info.st_nlink != 1 or info.st_mode & 0o077):
        raise ValueError('Verification lifetime lock is unsafe.')
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _root_rows():
    _safe_directory(VERIFY_BASE, private=True)
    rows = []
    for path in sorted(VERIFY_BASE.iterdir()):
        if path.name == VERIFY_LOCK:
            continue
        row = {'path': str(path), 'reason': 'Uncertain or protected verification root.'}
        try:
            _safe_directory(path)
            match = ROOT_NAME.fullmatch(path.name)
            result = _read_json(path / 'evidence/result.json')
            marker = result.get('retention')
            if (not match or not re.fullmatch(r'[0-9a-f]{40}(?:[0-9a-f]{24})?', result['commit'])
                    or result['commit'][:12] != match[1] or result['role'] != match[2]
                    or result['verdict'] not in ('PASS', 'PARTIAL')
                    or marker != {'finished': True, 'published': True, 'keep': False}
                    or any(type(value) is not bool for value in marker.values())):
                raise ValueError('Root is not positively finished, published and eligible.')
            started = datetime.datetime.fromisoformat(result['started'])
            finished = datetime.datetime.fromisoformat(result['finished'])
            if started.tzinfo is None or finished.tzinfo is None or finished < started:
                raise ValueError('Invalid verification times.')
            row.update(role=result['role'], finished=finished.timestamp(), reason='')
        except Exception:
            pass
        rows.append(row)
    for role in ('dev', 'edge'):
        eligible = [row for row in rows if row.get('role') == role]
        if eligible:
            max(eligible, key=lambda row: (row['finished'], row['path']))['reason'] = 'Newest finished run for ' + role
    return rows


def _orca_links(updater):
    dependencies = set()
    for path in set(updater.launchers()) | set(pathlib.Path('/usr/local/bin').glob('orca*')) | {updater.ROOT / 'current'}:
        if not path.is_symlink():
            raise ValueError('Unverifiable Orca launcher dependency.')
        dependencies.add(str(path.resolve(strict=True)))
    rc, start = updater.capture(['systemctl', 'show', 'orca-serve.service', '-p', 'ExecStart', '--value'])
    commands = re.findall(r'path=([^ ;{}]+)', start)
    if rc or not commands:
        raise ValueError('Orca ExecStart cannot be inspected.')
    wrapper = SERVE_WRAPPER
    for command in commands:
        path = pathlib.Path(command)
        if path == wrapper:
            info = wrapper.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != ROOT_UID or info.st_mode & 0o022:
                raise ValueError('Unsafe Orca ExecStart wrapper.')
            # This fixed wrapper launches current. A different wrapper is not a proof.
            if '/opt/orca/current/AppRun' not in wrapper.read_text():
                raise ValueError('Unknown Orca ExecStart wrapper.')
            dependencies.update(str((updater.ROOT / pathlib.Path(item).relative_to('/opt/orca')).resolve(strict=True)) for item in
                                re.findall(r'/opt/orca/(?:current|releases/[^\s\'";]+)', wrapper.read_text()))
        elif path.is_relative_to(updater.ROOT / 'releases'):
            dependencies.add(str(path.resolve(strict=True)))
        else:
            raise ValueError('Unknown Orca ExecStart dependency.')
    return dependencies


def _orca_rows():
    import om_orca_update as updater
    if not updater._MANAGEMENT_DEPTH or not updater._UPDATING:
        raise ValueError('Outside the locked Orca update transaction.')
    journal = updater.read_journal()
    if (not journal or journal['phase'] != 'accepted'
            or (journal.get('acceptance') or {}).get('server') != 'PASS'):
        raise ValueError('No accepted running-update proof.')
    current = updater.installed()
    if (not current['runtime'] or current['version'] != journal['selected']['version']
            or current['runtime'] != journal['acceptance'].get('runtime')):
        raise ValueError('Accepted release is not running.')
    current_order = tuple(map(int, updater.VERSION.fullmatch(current['version']).groups()))
    dependencies = _orca_links(updater)
    releases = updater.ROOT / 'releases'
    _safe_directory(releases)
    rows = []
    for path in sorted(releases.iterdir()):
        row = {'path': str(path), 'reason': 'Uncertain release identity or not older than running Orca.'}
        try:
            _safe_directory(path)
            tag = updater.version(path.name)
            _safe_directory(path / 'resources')
            for rel in ('AppRun', 'orca-ide', 'resources/bin/orca-ide', 'resources/app.asar.unpacked/out/cli/index.js'):
                artifact = path / rel
                _safe_directory(artifact.parent)
                if not stat.S_ISREG(artifact.lstat().st_mode):
                    raise ValueError('Incomplete or linked Orca release layout.')
            package = path / 'resources/app.asar'
            info = package.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != ROOT_UID or info.st_mode & 0o022
                    or updater.package_version(path) != tag):
                raise ValueError('Uncertain package identity.')
            order = tuple(map(int, updater.VERSION.fullmatch(tag).groups()))
            if order < current_order:
                row.update(order=order, reason='')
            if _overlaps(path, dependencies):
                row['reason'] = 'Orca launcher or service dependency.'
        except Exception:
            pass
        rows.append(row)
    older = [row for row in rows if 'order' in row]
    if older:
        max(older, key=lambda row: row['order'])['reason'] = 'One older Orca version.'
    return rows


_INSTALLED_HELPER = pathlib.Path('/usr/local/lib/om/lib/om_retention.py')
_ISOLATED_HELD = 75
_REMOVAL_STARTED = b'rollback removal started\n'


def _absent(path) -> bool:
    try:
        return not path.lstat()
    except OSError as error:
        return error.errno == errno.ENOENT


def _remove_isolated(path, expected_dev: int, expected_ino: int, *, rm_runner=None):
    """Inside a private mount namespace: recheck mounts and operand dev/ino, then exec stock rm."""
    path = pathlib.Path(path)
    if os.geteuid() != 0 or os.readlink(PROC / 'self/ns/mnt') == os.readlink(PROC / '1/ns/mnt'):
        raise ValueError('Isolated removal requires root in a private mount namespace.')
    _safe_directory(path.parent)
    if _overlaps(path, _mounts()):
        raise ValueError('Mounted; retained.')
    base_info, info = path.parent.lstat(), path.lstat()
    if (not path.name.startswith('kit-') or _rollback_identity(path, info) is None
            or info.st_dev != base_info.st_dev or (info.st_dev, info.st_ino) != (expected_dev, expected_ino)):
        raise ValueError('Rollback operand changed in isolated mount namespace.')
    argv = ['/usr/bin/rm', '-rf', '--one-file-system', '--', str(path)]
    if rm_runner is not None:
        return rm_runner(argv)
    os.write(1, _REMOVAL_STARTED)
    os.execv(argv[0], argv)


def _recheck_candidate(path, fingerprint, details, observed, *, protected, parent_dev):
    """Verify edge kit metadata is unchanged except for our own exact observed self-unlinks."""
    multi, fresh = details['multi'], {}
    fresh_fp, fresh_size = _tree(path, protected=protected, details=fresh, multi_identities=multi, parent_dev=parent_dev)
    if fresh_fp != fingerprint or fresh['multi'].keys() != multi.keys():
        return False, 0
    for ident, orig in multi.items():
        cur, exp = fresh['multi'][ident], observed.get(ident)
        if (cur != orig) if exp is None else (not exp or cur != exp[:2] or exp[0] != orig[0] - exp[2]):
            return False, 0
    return True, fresh_size


def _prune(base, refresh, *, apply, check=lambda: None, removal_fds=(), block_in_use=False, edge_kits=False,
           before_edge_removal=None):
    report, active = _report(), base
    track_kit_hardlinks = edge_kits or block_in_use
    in_use = lambda m, p, i=False: (('Mounted and held by a live process.' if (p or i) else 'Mounted; retained.')
                                    if m else ('Held by a live process.' if p else 'A process holds a tree inode.'))
    try:
        if os.geteuid() != 0:
            raise ValueError('Retention requires root.')
        check()
        base_dev, rows = (base.lstat().st_dev if track_kit_hardlinks else None), refresh()
        # Complete global safety discovery before any removal, including a dry run.
        mounts, uses, candidates = _mounts(), _process_paths(), []
        for row in rows:
            path = pathlib.Path(row['path'])
            if path.parent != base:
                raise ValueError('Resource is outside its retention root.')
            if row['reason']:
                report['kept'].append(row); continue
            mounted, held_path = _overlaps(path, mounts), _overlaps(path, uses)
            if mounted or held_path:
                (_block(report, path, in_use(mounted, held_path)) if block_in_use
                 else report['kept'].append(dict(row, reason='Mounted or held by a live process.')))
                continue
            identities, details = set(), ({} if track_kit_hardlinks and path.name.startswith('kit-') else None)
            try:
                fingerprint, size = _tree(path, identities, protected=base != VERIFY_BASE, details=details, parent_dev=base_dev)
            except Exception as error:
                _block(report, path, 'Tree inspection held: ' + type(error).__name__); continue
            if identities & uses:
                (_block(report, path, 'A process holds a tree inode.') if block_in_use
                 else report['kept'].append(dict(row, reason='A process holds a tree inode.', bytes=size)))
            else:
                candidates.append((row, fingerprint, size, identities, details))
        observed = {}
        for idx, (row, fingerprint, size, identities, details) in enumerate(candidates):
            path = pathlib.Path(row['path'])
            check()
            fresh = {item['path']: item for item in refresh()}.get(str(path))
            mounted, uses = _overlaps(path, _mounts()), _process_paths()
            held_path, held_inode = _overlaps(path, uses), bool(identities & uses)
            if not fresh or fresh['reason'] or mounted or held_path or held_inode:
                _block(report, path, in_use(mounted, held_path, held_inode)
                       if block_in_use and fresh and not fresh['reason'] else 'Eligibility or dependencies changed; retained.')
                continue
            try:
                ok, freed_size = (_recheck_candidate(path, fingerprint, details, observed, protected=base != VERIFY_BASE, parent_dev=base_dev)
                                  if details is not None else (_tree(path, protected=base != VERIFY_BASE) == (fingerprint, size), size))
            except Exception:
                ok, freed_size = False, 0
            if not ok:
                _block(report, path, 'Eligibility or dependencies changed; retained.'); continue
            if not apply:
                report['would_remove'].append(dict(row, bytes=freed_size)); continue
            fds, watched, argv = [], [], ['/usr/bin/rm', '-rf', '--one-file-system', '--', str(path)]
            isolated = details is not None and edge_kits
            try:
                if details is not None:
                    for ident in details['ext_links'].keys() & set().union(*(c[4]['multi'] for c in candidates[idx + 1:] if c[4])):
                        try:
                            fds.append(fd := os.open(details['multi_paths'][ident], os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC))
                            pre = os.fstat(fd)
                        except OSError:
                            pre = None
                        exp = observed.get(ident)
                        if (pre is None or exp is False or (pre.st_dev, pre.st_ino) != ident
                                or (pre.st_nlink, pre.st_ctime_ns) != (exp[:2] if exp else details['multi'][ident])):
                            _block(report, path, 'Shared inode changed before removal.'); argv = None; break
                        watched.append((ident, fd, pre, details['ext_links'][ident]))
                    else:
                        if isolated:
                            argv = ['/usr/bin/unshare', '--mount', '--propagation', 'private', '/usr/bin/python3', '-I',
                                    str(_INSTALLED_HELPER), '--remove-isolated', str(path), *map(str, details['root_ident'])]
                    if argv is None:
                        continue
                    if isolated:
                        try:
                            if before_edge_removal is None:
                                raise ValueError('Release transaction attempt recording unavailable.')
                            before_edge_removal(path)
                        except (Exception, KeyboardInterrupt) as error:
                            _block(report, path, 'Isolated removal not started; could not save attempt (' + type(error).__name__ + ').')
                            break
                active = path
                try:
                    result = subprocess.run(argv, stdin=subprocess.DEVNULL,
                                            stdout=subprocess.PIPE if isolated else subprocess.DEVNULL,
                                            stderr=subprocess.DEVNULL, timeout=300, pass_fds=removal_fds)
                except OSError:
                    if not isolated:
                        raise
                    _block(report, path, 'Isolated removal not started; retained.')
                    active = base
                    continue
                if isolated and result.returncode and (
                        result.returncode == _ISOLATED_HELD or _REMOVAL_STARTED not in (result.stdout or b'')):
                    _block(report, path, 'Isolated removal not started; mount, operand or launch check held.')
                    active = base
                    continue
                if result.returncode or (not _absent(path) if isolated else os.path.lexists(path)):
                    raise ValueError('Removal incomplete; inspect ' + str(path))
                meta = lambda s: (s.st_mode, s.st_uid, s.st_gid, s.st_size, s.st_mtime_ns)
                for ident, fd, pre, delta in watched:
                    post, prev = os.fstat(fd), observed.get(ident)
                    observed[ident] = ((post.st_nlink, post.st_ctime_ns, (prev[2] if prev else 0) + delta)
                                       if (meta(post) == meta(pre) and post.st_nlink == pre.st_nlink - delta >= 1
                                           and post.st_ctime_ns >= pre.st_ctime_ns) else False)
            finally:
                for fd in fds:
                    os.close(fd)
            report['removed'].append(dict(row, bytes=freed_size))
            report['bytes_removed'] += freed_size
            active = base
    except (Exception, KeyboardInterrupt) as error:
        entry = {'path': str(active), 'reason': 'Retention held: ' + type(error).__name__ + ': ' + str(error)}
        if block_in_use and active != base and not _absent(active):
            entry['incomplete'] = True
        report['blocked'].append(entry)
    return report


def prune_orca_after_update(*, apply=True, staging=None):
    import om_orca_update as updater
    # Post-acceptance filesystem cleanup redeems no further unit/profile effect.
    # Keep current admission checks, the management lock and exact runtime proof.
    report = _prune(updater.ROOT / 'releases', _orca_rows, apply=apply,
                    check=updater._effect_check)
    staging_target = updater.STAGING if staging is None else pathlib.Path(staging)
    if not report['blocked'] and staging_target.is_dir() and not staging_target.is_symlink():
        staging_report = prune_orca_staging(staging_target, keep=INSTALLER_KEEP_PER_TOOL, apply=apply)
        report['staging'] = staging_report
        report['bytes_removed'] += staging_report['bytes_removed']
    return report


def prune_test_roots(fd, *, apply=True):
    return _prune(VERIFY_BASE, _root_rows, apply=apply, check=lambda: _verify_lock(fd), removal_fds=(fd,))


# ---------- FB-14: Orca staging pruner, safe daily user hygiene & root retention ----------


def _entry_bytes(path: pathlib.Path) -> int:
    """Allocated bytes of a single file or directory tree without following symlinks."""
    try:
        info = path.lstat()
    except OSError:
        return 0
    if not stat.S_ISDIR(info.st_mode):
        return (getattr(info, 'st_blocks', 0) or 0) * 512
    total = (getattr(info, 'st_blocks', 0) or 0) * 512
    stack = [path]
    count = 0
    while stack:
        cur = stack.pop()
        count += 1
        if count > SCAN_LIMIT:
            break
        try:
            for child in cur.iterdir():
                cinfo = child.lstat()
                total += (getattr(cinfo, 'st_blocks', 0) or 0) * 512
                if stat.S_ISDIR(cinfo.st_mode):
                    stack.append(child)
        except OSError:
            continue
    return total


def _remove_user_entry(path: pathlib.Path) -> None:
    """Remove a non-symlink regular file or directory tree owned by the current user."""
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode):
        raise ValueError('Refusing to remove symlink: ' + str(path))
    if stat.S_ISDIR(info.st_mode):
        shutil.rmtree(path)
    else:
        path.unlink()


def _is_protected_user_path(path: pathlib.Path, home: pathlib.Path) -> bool:
    """True when `path` is inside any hard-protected user tree (evidence, archive, orca, pod, worktrees, dev)."""
    try:
        resolved_home = home.resolve()
        candidate = pathlib.Path(os.path.abspath(str(path)))
        resolved_candidate = path.resolve()
    except OSError:
        return True
    for rel in PROTECTED_USER_ROOTS:
        raw_root = pathlib.Path(os.path.abspath(str(home / rel)))
        try:
            resolved_root = (resolved_home / rel).resolve()
        except OSError:
            resolved_root = resolved_home / rel
        for check_path, check_root in ((candidate, raw_root), (resolved_candidate, resolved_root)):
            if check_path == check_root or check_path.is_relative_to(check_root):
                return True
    return False


def prune_orca_staging(staging_dir=None, *, keep: int = INSTALLER_KEEP_PER_TOOL, apply: bool = True) -> dict:
    """Prune stale Orca staging directories under `~/.local/state/om/installers/orca-update` (FB-14).

    Keeps the newest `keep` staging directories by mtime; skips symlinks and anything non-directory.
    """
    report = _report()
    if staging_dir is None:
        import om_orca_update as updater
        staging_dir = updater.STAGING
    base = pathlib.Path(staging_dir)
    if base.is_symlink():
        return _block(report, base, 'Orca staging root is a symlink.')
    if not base.is_dir():
        return report
    rows = []
    try:
        entries = list(base.iterdir())
    except OSError as error:
        return _block(report, base, 'Cannot read Orca staging dir: ' + type(error).__name__)
    for entry in entries:
        try:
            info = entry.lstat()
        except OSError:
            continue
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            report['kept'].append({'path': str(entry), 'reason': 'Not a regular staging directory.'})
            continue
        rows.append((info.st_mtime_ns, entry.name, entry))
    rows.sort(key=lambda item: (item[0], item[1]), reverse=True)
    keep_n = max(0, int(keep))
    for idx, (_, _, entry) in enumerate(rows):
        if idx < keep_n:
            report['kept'].append({'path': str(entry), 'reason': f'Within newest {keep_n} Orca staging dirs.'})
            continue
        size = _entry_bytes(entry)
        if not apply:
            report['would_remove'].append({'path': str(entry), 'bytes': size, 'reason': 'Stale Orca staging dir.'})
            continue
        try:
            shutil.rmtree(entry)
            report['removed'].append({'path': str(entry), 'bytes': size, 'reason': 'Stale Orca staging dir.'})
            report['bytes_removed'] += size
        except OSError as error:
            _block(report, entry, 'Failed to remove staging dir: ' + type(error).__name__)
    return report


def _default_pod_status_runner() -> tuple[int, str]:
    try:
        proc = subprocess.run(['pod', 'status', '--all', '--json'], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15)
        return proc.returncode, proc.stdout
    except (OSError, subprocess.TimeoutExpired):
        return 1, ''


def _discover_open_pod_objectives(home: pathlib.Path, *, pod_runner=None) -> tuple[set[tuple[str, str]], set[str], bool]:
    """Read open Pod objectives via `pod status --all --json` (`pod-objectives/v1`, `om_pod_reads.objectives`).

    Returns `(open_repo_tasks, referenced_tokens, ok)`. Never writes or deletes anything under `~/.local/state/pod`.
    Fails closed (`ok=False`) on any Pod error, malformed output, or unreadable objective (`row.problem`),
    so callers keep all task caches and transcripts whenever Pod state cannot be verified with certainty.
    """
    import om_pod_reads
    open_tasks: set[tuple[str, str]] = set()
    tokens: set[str] = set()
    try:
        rc, out = (_default_pod_status_runner() if pod_runner is None else pod_runner())
        rows = om_pod_reads.objectives(rc, out)
    except (om_pod_reads.Problem, OSError, ValueError, TypeError):
        return open_tasks, tokens, False
    for row in rows:
        if row.problem:
            return open_tasks, tokens, False
        repo_name = row.repository.rsplit('/', 1)[-1]
        open_tasks.add((repo_name, row.objective))
        tokens.add(row.objective)
        if row.run:
            tokens.add(row.run)
        if row.worktree:
            wt_path = pathlib.Path(row.worktree)
            if len(wt_path.parts) >= 2:
                open_tasks.add((wt_path.parent.name, wt_path.name))
                tokens.add(wt_path.name)
        for item in row.unaccepted or ():
            for val in item:
                if isinstance(val, str) and val:
                    tokens.add(val)
    return open_tasks, tokens, True


_LSOF_SOCKET_SUFFIX = re.compile(r' type=(?:STREAM|DGRAM|SEQPACKET|RAW|RDM|PACKET)\Z')


def _proc_open_paths(*, proc: pathlib.Path | None = None) -> tuple[set[str], bool, str]:
    """Scan `/proc` for live open paths (`cwd`, `root`, `exe`, `fd/*`, `maps`, `net/unix`) without stat'ing FUSE mounts."""
    proc_root = PROC if proc is None else pathlib.Path(proc)
    paths: set[str] = set()
    networks: set[int] = set()
    try:
        entries = list(proc_root.iterdir())
    except OSError as error:
        return paths, False, f'Open-file check (/proc) failed ({type(error).__name__}).'
    for process in entries:
        if not process.name.isdigit():
            continue
        try:
            stamp = (process / 'stat').read_text().rsplit(')', 1)[1].split()
            if not stamp or stamp[0] == 'Z':
                continue
            start_time = stamp[19] if len(stamp) > 19 else ''
            network = (process / 'ns/net').stat().st_ino
            if network not in networks:
                sockets = (process / 'net/unix').read_text().splitlines()
                if not sockets or not sockets[0].startswith('Num'):
                    return set(), False, 'Open-file check (/proc) socket inventory is incomplete.'
                for line in sockets[1:]:
                    fields = line.split(None, 7)
                    if len(fields) < 7:
                        return set(), False, 'Open-file check (/proc) socket inventory is incomplete.'
                    if len(fields) == 8 and fields[7].startswith('/'):
                        raw_sock = fields[7]
                        paths.add(raw_sock)
                        cleaned_sock = raw_sock.removesuffix(' (deleted)')
                        if cleaned_sock != raw_sock and cleaned_sock.startswith('/'):
                            paths.add(cleaned_sock)
                networks.add(network)
            links = [process / p for p in ('cwd', 'root', 'exe')]
            if process.name != str(os.getpid()):        # the clean-up holds open what it is about to remove
                links.extend((process / 'fd').iterdir())
            for link in links:
                try:
                    raw = os.readlink(link)
                except (FileNotFoundError, ProcessLookupError):
                    continue
                if raw.startswith('/'):
                    paths.add(raw)
                    cleaned = raw.removesuffix(' (deleted)')
                    if cleaned != raw and cleaned.startswith('/'):
                        paths.add(cleaned)
            for line in (process / 'maps').read_text().splitlines():
                fields = line.split(None, 5)
                if len(fields) >= 5 and ':' in fields[3]:
                    major, minor = fields[3].split(':', 1)
                    ino = int(fields[4])
                    if ino:
                        paths.add((os.makedev(int(major, 16), int(minor, 16)), ino))
                if len(fields) == 6 and fields[5].startswith('/'):
                    raw_map = fields[5]
                    for variant in (raw_map, raw_map.replace('\\012', '\n')):
                        if variant.startswith('/'):
                            paths.add(variant)
                            cleaned_map = variant.removesuffix(' (deleted)')
                            if cleaned_map != variant and cleaned_map.startswith('/'):
                                paths.add(cleaned_map)
            after_stamp = (process / 'stat').read_text().rsplit(')', 1)[1].split()
            if (after_stamp[19] if len(after_stamp) > 19 else '') != start_time:
                return set(), False, 'A process changed identity during open-file inspection.'
        except (FileNotFoundError, ProcessLookupError):
            continue  # Process exited mid-scan.
        except PermissionError:
            return set(), False, 'Live process open-file descriptors are unreadable.'
        except (OSError, ValueError, IndexError) as error:
            return set(), False, f'Open-file check (/proc) failed ({type(error).__name__}).'
    return paths, True, ''


def _discover_open_paths(*, open_paths_runner=None, proc: pathlib.Path | None = None) -> tuple[set[str], bool, str]:
    """Return `(open_paths, ok, reason)` from `/proc` (root) or an injected runner; fail closed on uncertainty."""
    paths: set[str] = set()
    if open_paths_runner is None:
        if os.geteuid() != ROOT_UID:
            return paths, False, 'Complete /tmp open-file inventory requires root.'
        return _proc_open_paths(proc=proc)
    try:
        res = open_paths_runner()
    except Exception as error:
        return paths, False, f'Open-file check failed ({type(error).__name__}).'
    if isinstance(res, tuple) and len(res) == 3:
        rc, out, err = res
    elif isinstance(res, tuple) and len(res) == 2:
        rc, out, err = res[0], res[1], ''
    else:
        return paths, False, 'Open-file check returned invalid result.'
    if rc != 0:
        return paths, False, f'Open-file check exited {rc}.'
    if isinstance(err, str) and err.strip():
        return paths, False, 'Open-file check reported incomplete diagnostics.'
    for line in out.splitlines():
        if not line.startswith('n'):
            continue
        raw = line[1:]
        low = raw.lower()
        if 'permission denied' in low or '(readlink:' in low or '(stat:' in low:
            return set(), False, 'Open-file check had unreadable descriptors.'
        if raw.startswith('/'):
            paths.add(raw)
            cleaned = raw.removesuffix(' (deleted)')
            if cleaned != raw and cleaned.startswith('/'):
                paths.add(cleaned)
            stripped = _LSOF_SOCKET_SUFFIX.sub('', cleaned)
            if stripped != cleaned and stripped.startswith('/'):
                paths.add(stripped)
    return paths, True, ''


def _is_protected_tmp_name(name: str) -> bool:
    name_low = name.lower()
    return name_low.endswith(('.lock', '.pid', '.sock')) or '.lock' in name_low


def _tmp_dir_safe_to_prune(entry: pathlib.Path, now_ts: float, target_uid: int, max_age_s: float,
                           open_paths: set[str], mounts: set[str], root_dev: int) -> tuple[bool, str]:
    """Verify a candidate /tmp directory has no recent, foreign, protected, mounted, or open descendants."""
    stack = [entry]
    count = 0
    while stack:
        cur = stack.pop()
        count += 1
        if count > SCAN_LIMIT:
            return False, 'Directory exceeds scan limit; kept.'
        try:
            info = cur.lstat()
        except OSError:
            return False, 'Directory entry unreadable; kept.'
        if info.st_dev != root_dev:
            return False, 'Directory crosses filesystem boundary; kept.'
        if _overlaps(cur, mounts):
            return False, 'Directory is or contains a mount point; kept.'
        if info.st_uid != target_uid:
            return False, 'Directory contains foreign-owned entry; kept.'
        if stat.S_ISLNK(info.st_mode):
            return False, 'Directory contains symlink; kept.'
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            return False, 'Directory contains socket, FIFO or special file; kept.'
        if cur != entry and _is_protected_tmp_name(cur.name):
            return False, 'Directory contains lock, pid or socket file; kept.'
        if now_ts - info.st_mtime < max_age_s:
            return False, 'Directory contains recently modified entry; kept.'
        if (info.st_dev, info.st_ino) in open_paths or _overlaps(cur, open_paths):
            return False, 'Directory entry is held open by a live process.'
        if stat.S_ISDIR(info.st_mode):
            try:
                stack.extend(cur.iterdir())
            except OSError:
                return False, 'Directory unreadable; kept.'
    return True, ''


def _prune_node_compile_cache(cache_dir: pathlib.Path, open_paths: set[str], mounts: set[str], root_dev: int, *,
                              target_uid: int, max_bytes: int, max_files: int, apply: bool, report: dict) -> int:
    """Cap `/tmp/node-compile-cache` to `max_bytes` and `max_files` by removing oldest non-open files."""
    files: list[tuple[int, int, pathlib.Path]] = []
    subdirs: list[pathlib.Path] = []
    total = 0
    stack = [cache_dir]
    count = 0
    while stack:
        cur = stack.pop()
        count += 1
        if count > SCAN_LIMIT:
            _block(report, cache_dir, 'node-compile-cache exceeds scan limit; kept.')
            return 0
        try:
            cur_info = cur.lstat()
        except OSError:
            continue
        if cur_info.st_dev != root_dev or _overlaps(cur, mounts):
            continue
        try:
            children = list(cur.iterdir())
        except OSError:
            continue
        for child in children:
            try:
                cinfo = child.lstat()
            except OSError:
                continue
            if stat.S_ISLNK(cinfo.st_mode) or cinfo.st_uid != target_uid or cinfo.st_dev != root_dev:
                continue
            if _overlaps(child, mounts):
                continue
            if stat.S_ISDIR(cinfo.st_mode):
                subdirs.append(child)
                stack.append(child)
            elif stat.S_ISREG(cinfo.st_mode):
                size = ((getattr(cinfo, 'st_blocks', 0) or 0) * 512) or cinfo.st_size
                total += size
                files.append((cinfo.st_mtime_ns, size, child))
    if total <= max_bytes and len(files) <= max_files:
        report['kept'].append({'path': str(cache_dir), 'reason': 'node-compile-cache within size and file caps.'})
        return 0
    files.sort(key=lambda item: (item[0], str(item[2])))
    freed = 0
    left = len(files)
    for _, size, fpath in files:
        if total - freed <= max_bytes and left <= max_files:
            break
        try:
            finfo = fpath.lstat()
        except OSError:
            continue
        if (finfo.st_dev, finfo.st_ino) in open_paths or _overlaps(fpath, open_paths):
            continue
        if not apply:
            report['would_remove'].append({'path': str(fpath), 'bytes': size, 'reason': 'node-compile-cache over size or file cap.'})
            freed += size
            left -= 1
            continue
        try:
            fpath.unlink()
            report['removed'].append({'path': str(fpath), 'bytes': size, 'reason': 'node-compile-cache over size or file cap.'})
            report['bytes_removed'] += size
            freed += size
            left -= 1
        except OSError as error:
            _block(report, fpath, 'Removal failed: ' + type(error).__name__)
    if apply:
        for dpath in sorted(subdirs, key=lambda p: len(p.parts), reverse=True):
            if _overlaps(dpath, open_paths):
                continue
            try:
                resolved = dpath.resolve()
            except OSError:
                resolved = dpath
            if resolved != dpath and _overlaps(resolved, open_paths):
                continue
            try:
                if not any(dpath.iterdir()):
                    dpath.rmdir()
            except OSError:
                pass
    return freed


_CLAUDE_SESSION_ID_RE = re.compile(r'[A-Za-z0-9._-]+\Z')
_CLAUDE_SESSION_UUID_RE = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z')
_CLAUDE_TRANSCRIPT_LINE_LIMIT = 16 * 1024 * 1024
_DIRECTORY_READ_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _read_owned_regular_bytes(path: pathlib.Path, target_uid: int, *, limit: int) -> bytes:
    """Read a bounded regular non-symlink file owned by `target_uid`."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != target_uid:
            raise ValueError('Unsafe or foreign-owned Claude state file.')
        chunks = []
        total = 0
        while True:
            chunk = os.read(fd, min(65536, limit + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise ValueError('Claude state file exceeds size limit.')
            chunks.append(chunk)
        return b''.join(chunks)
    finally:
        os.close(fd)


def _extract_scratchpad_values(obj) -> list[str]:
    """Iteratively collect all `scratchpadDirectory` values from a parsed JSON object."""
    values: list[str] = []
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            if 'scratchpadDirectory' in cur:
                val = cur['scratchpadDirectory']
                if val is not None:
                    if not isinstance(val, str):
                        raise ValueError('Malformed scratchpadDirectory value in Claude transcript.')
                    values.append(val)
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)
    return values


def _scan_transcript_scratchpad_ids(path: pathlib.Path, target_uid: int, known: dict | None = None) -> set[str]:
    """Stream a `target_uid`-owned JSONL transcript for `/claude-<uid>/s/<id>` scratchpad refs.

    `known` keeps, for one run, how far each log was read and what it named; an appended log is read on from there."""
    seg_re = re.compile(rf'/claude-{target_uid}/s/([^/]+)')
    found: set[str] = set()
    known = {} if known is None else known
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != target_uid:
            raise ValueError('Unsafe or foreign-owned Claude transcript.')
        inode, done, tail, ids = known.get(str(path), (None, 0, b'', frozenset()))
        if inode == (info.st_dev, info.st_ino) and info.st_size >= done:
            stream.seek(done - len(tail))
            if stream.read(len(tail)) == tail:      # the bytes before the known end are unchanged: only appended to
                found.update(ids)
            else:
                done, tail = 0, b''
        else:
            done, tail = 0, b''
        stream.seek(done)
        while raw_line := stream.readline(_CLAUDE_TRANSCRIPT_LINE_LIMIT + 1):
            if len(raw_line) > _CLAUDE_TRANSCRIPT_LINE_LIMIT:
                raise ValueError('Claude transcript line exceeds size limit.')
            if raw_line.endswith(b'\n'):
                done, tail = done + len(raw_line), (tail + raw_line)[-4096:]
            if not raw_line.strip():
                continue
            try:
                record = json.loads(raw_line)
            except (ValueError, RecursionError) as error:
                raise ValueError('Unreadable JSON line in Claude transcript.') from error
            for val in _extract_scratchpad_values(record):
                match = seg_re.search(val)
                if match:
                    found.add(match.group(1))
        known[str(path)] = ((info.st_dev, info.st_ino), done, tail, frozenset(found))
    return found


def _pid_is_live_for_uid(proc_root: pathlib.Path, pid: int, target_uid: int) -> bool:
    pdir = proc_root / str(pid)
    try:
        if pdir.lstat().st_uid != target_uid:
            return False
        stamp = (pdir / 'stat').read_text().rsplit(')', 1)[1].split()
        return bool(stamp) and stamp[0] != 'Z'
    except (FileNotFoundError, ProcessLookupError):
        return False


def _discover_live_claude_session_dirs(target_uid: int, *, proc: pathlib.Path | None = None,
                                       claude_state_dir: pathlib.Path | None = None,
                                       session_ids: set[str] | None = None,
                                       known: dict | None = None) -> tuple[set[str], bool, str]:
    """Map live `target_uid` Claude processes to their `/tmp/claude-<uid>/s/<id>` names; fail closed on uncertainty.

    A worker started under an Orca Claude profile keeps its session record in that profile. Its transcript is
    in the profile's own projects directory, or in the shared one when the profile links to it (#1281).
    `session_ids`, when given, also receives the live sessions' own ids."""
    proc_root = PROC if proc is None else pathlib.Path(proc)
    if claude_state_dir is None:
        try:
            state_root = pathlib.Path(pwd.getpwuid(target_uid).pw_dir) / '.local/state/claude'
        except KeyError:
            return set(), False, f'Cannot resolve home directory for uid {target_uid}.'
    else:
        state_root = pathlib.Path(claude_state_dir)

    live_claude_pids: set[int] = set()
    try:
        proc_entries = list(proc_root.iterdir())
    except OSError as error:
        return set(), False, f'Cannot scan /proc for live Claude processes ({type(error).__name__}).'
    for entry in proc_entries:
        if not entry.name.isdigit():
            continue
        try:
            pinfo = entry.lstat()
            if pinfo.st_uid != target_uid:
                continue
            stamp = (entry / 'stat').read_text().rsplit(')', 1)[1].split()
            if not stamp or stamp[0] == 'Z':
                continue
            comm = (entry / 'comm').read_text().strip()
        except (FileNotFoundError, ProcessLookupError):
            continue
        except (OSError, IndexError) as error:
            return set(), False, f'Cannot inspect live process {entry.name} ({type(error).__name__}).'
        if comm == 'claude':
            live_claude_pids.add(int(entry.name))

    sessions_dir = state_root / 'sessions'
    projects_dir = state_root / 'projects'
    try:
        st_info = state_root.lstat()
    except FileNotFoundError:
        if not live_claude_pids:
            return set(), True, ''
        return set(), False, 'Claude state directory missing while Claude processes are running.'
    except OSError as error:
        return set(), False, f'Cannot stat Claude state directory ({type(error).__name__}).'
    if stat.S_ISLNK(st_info.st_mode) or not stat.S_ISDIR(st_info.st_mode) or st_info.st_uid != target_uid:
        return set(), False, 'Claude state directory is unsafe or foreign-owned.'

    try:
        sess_info = sessions_dir.lstat()
    except FileNotFoundError:
        if not live_claude_pids:
            return set(), True, ''
        return set(), False, 'Claude sessions directory missing while Claude processes are running.'
    except OSError as error:
        return set(), False, f'Cannot stat Claude sessions directory ({type(error).__name__}).'
    if stat.S_ISLNK(sess_info.st_mode) or not stat.S_ISDIR(sess_info.st_mode) or sess_info.st_uid != target_uid:
        return set(), False, 'Claude sessions directory is unsafe or foreign-owned.'

    # Also include any live target_uid PID recorded in sessions/*.json even if its comm differs.
    try:
        record_dirs, homes = _claude_record_dirs(state_root)
        session_files = sorted(item for folder in record_dirs for item in folder.iterdir())
    except (OSError, IndexError) as error:
        return set(), False, f'Cannot read Claude sessions directory ({type(error).__name__}).'
    live_pids = set(live_claude_pids)
    for item in session_files:
        if not item.name.endswith('.json'):
            continue
        stem = item.name[:-5]
        if stem.isdigit():
            pid = int(stem)
            try:
                if _pid_is_live_for_uid(proc_root, pid, target_uid):
                    live_pids.add(pid)
            except (OSError, IndexError) as error:
                return set(), False, f'Cannot verify Claude session pid {pid} ({type(error).__name__}).'

    if not live_pids:
        return set(), True, ''

    try:
        proj_info = projects_dir.lstat()
    except OSError as error:
        return set(), False, f'Claude projects directory unavailable ({type(error).__name__}).'
    if stat.S_ISLNK(proj_info.st_mode) or not stat.S_ISDIR(proj_info.st_mode) or proj_info.st_uid != target_uid:
        return set(), False, 'Claude projects directory is unsafe or foreign-owned.'
    try:
        project_subdirs = []
        own_projects = [home / 'projects' for home in homes
                        if (home / 'projects').is_dir() and not (home / 'projects').samefile(projects_dir)]
        for subdir in sorted(item for folder in (projects_dir, *own_projects) for item in folder.iterdir()):
            try:
                sd_info = subdir.lstat()
            except OSError:
                continue
            if not stat.S_ISLNK(sd_info.st_mode) and stat.S_ISDIR(sd_info.st_mode) and sd_info.st_uid == target_uid:
                project_subdirs.append(subdir)
    except OSError as error:
        return set(), False, f'Cannot read Claude projects directory ({type(error).__name__}).'

    live_scratch_ids: set[str] = set()
    for pid in sorted(live_pids):
        try:
            started = (proc_root / str(pid) / 'stat').read_text().rsplit(')', 1)[1].split()[19]
        except (FileNotFoundError, ProcessLookupError):
            started = None
        except (OSError, IndexError) as error:
            return set(), False, f'Cannot verify Claude process {pid} ({type(error).__name__}).'
        docs, stale = [], False
        for folder in record_dirs:
            try:
                doc = json.loads(_read_owned_regular_bytes(folder / f'{pid}.json', target_uid, limit=65536))
            except FileNotFoundError:
                continue
            except (OSError, ValueError, TypeError) as error:
                return set(), False, f'Live Claude session record {pid} is unreadable ({type(error).__name__}).'
            if (started is not None and isinstance(doc, dict) and isinstance(doc.get('procStart'), str)
                    and doc['procStart'] != started):
                stale = True            # an ended process had this PID; its record says nothing about this one
                continue
            docs.append(doc)
        if not docs:
            if stale and pid not in live_claude_pids:
                continue                # the PID now belongs to a process that is not Claude
            try:
                if not _pid_is_live_for_uid(proc_root, pid, target_uid):
                    continue
            except (OSError, IndexError) as error:
                return set(), False, f'Cannot verify Claude process {pid} ({type(error).__name__}).'
            return set(), False, f'Live Claude process {pid} has no session record.'
        for doc in docs:
            if not isinstance(doc, dict):
                return set(), False, f'Live Claude session record {pid} is malformed.'
            session_id = doc.get('sessionId')
            if not isinstance(session_id, str) or not _CLAUDE_SESSION_ID_RE.fullmatch(session_id):
                return set(), False, f'Live Claude session record {pid} has invalid sessionId.'
            if session_ids is not None:
                session_ids.add(session_id)
            transcripts = [subdir / f'{session_id}.jsonl' for subdir in project_subdirs
                           if os.path.lexists(subdir / f'{session_id}.jsonl')]
            if not transcripts:
                try:
                    if not _pid_is_live_for_uid(proc_root, pid, target_uid):
                        continue
                except (OSError, IndexError) as error:
                    return set(), False, f'Cannot verify Claude process {pid} ({type(error).__name__}).'
                return set(), False, f'Live Claude session {pid} transcript is missing.'
            for transcript in transcripts:
                try:
                    live_scratch_ids.update(_scan_transcript_scratchpad_ids(transcript, target_uid, known))
                except (OSError, ValueError) as error:
                    return set(), False, f'Live Claude session {pid} transcript is unreadable ({type(error).__name__}).'
    return live_scratch_ids, True, ''


def _walk_claude_scratchpad(parent_fd: int, root_fd: int, path: pathlib.Path, *,
                            target_uid: int, root_dev: int, stale_before: float,
                            open_paths: set[str], mounts: set[str], remove: bool = False) -> tuple[int, int]:
    """Check each entry and optionally remove it relative to its already open parent; `(bytes, entries)`.

    Names decide nothing here: a repository copy holds files such as theme.lock.json, and a lock in use is
    held open. A symlink is removed itself, never followed; so is a socket or pipe a test left."""
    count = 0

    def check(info, item):
        nonlocal count
        count += 1
        if count > SCAN_LIMIT:
            raise ValueError('Directory exceeds scan limit.')
        if info.st_dev != root_dev or _overlaps(item, mounts):
            raise ValueError('Directory crosses a filesystem or mount boundary.')
        if info.st_uid != target_uid:
            raise ValueError('Directory contains a foreign-owned entry.')
        if info.st_mtime > stale_before:
            raise ValueError('Directory contains a recently modified entry.')
        if (info.st_dev, info.st_ino) in open_paths or _overlaps(item, open_paths):
            raise ValueError('Directory entry is held open by a live process.')

    def visit(parent, fd, item):
        info = os.fstat(fd)
        if not os.path.samestat(info, os.lstat(item.name, dir_fd=parent)):
            raise ValueError('Directory changed during inspection.')
        check(info, item)
        size = info.st_blocks * 512
        for name in os.listdir(fd):
            child = item / name
            child_info = os.lstat(name, dir_fd=fd)
            if stat.S_ISDIR(child_info.st_mode):
                child_fd = os.open(name, _DIRECTORY_READ_FLAGS, dir_fd=fd)
                try:
                    if not os.path.samestat(child_info, os.fstat(child_fd)):
                        raise ValueError('Child directory changed during inspection.')
                    size += visit(fd, child_fd, child)
                finally:
                    os.close(child_fd)
            elif not (stat.S_ISBLK(child_info.st_mode) or stat.S_ISCHR(child_info.st_mode)):
                check(child_info, child)
                size += child_info.st_blocks * 512
                if remove:
                    os.unlink(name, dir_fd=fd)
            else:
                raise ValueError('Directory contains a device.')
        if remove:
            if not os.path.samestat(info, os.lstat(item.name, dir_fd=parent)):
                raise ValueError('Directory changed during removal.')
            os.rmdir(item.name, dir_fd=parent)
        return size

    return visit(parent_fd, root_fd, path), count


def _git_as_owner(repo: pathlib.Path, *args: str) -> list[str]:
    """Lines of one read-only Git command in a scratch copy or checkout, as its owner and never as root.

    `as_owner` closes stdin for the command, so everything Git needs is an argument."""
    from om_core import as_owner
    argv = as_owner(['/usr/bin/env', 'GIT_OPTIONAL_LOCKS=0', 'GIT_NO_LAZY_FETCH=1', '/usr/bin/git',
                     '-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=/dev/null', '-C', str(repo), *args])
    return subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          timeout=120, check=True).stdout.decode(errors='surrogateescape').splitlines()


def _unsaved_work(folder: pathlib.Path, checkouts: list[pathlib.Path]) -> str:
    """Name the Git copy in `folder` that holds changes, or commits no checkout's branch or tag has; '' without one."""
    def fail(error):
        raise error

    for base, dirs, files in os.walk(folder, onerror=fail):
        repo = pathlib.Path(base)
        commits: list[str] = []
        if '.git' in dirs or '.git' in files:
            # Hidden index flags (skip-worktree, assume-unchanged) would keep a change out of the status.
            if (_git_as_owner(repo, 'status', '--porcelain', '--untracked-files=all', '--ignore-submodules=none')
                    or any(not row.startswith('H ') for row in _git_as_owner(repo, 'ls-files', '-v'))):
                return f'{repo}: changed files.'
            own, common = (os.path.realpath(repo / row) for row in
                           _git_as_owner(repo, 'rev-parse', '--git-dir', '--git-common-dir'))
            if own != common:           # a linked worktree: only its HEAD is its own
                commits = _git_as_owner(repo, 'log', '-g', '--format=%H', 'HEAD')
        if 'HEAD' in files and 'objects' in dirs and 'refs' in dirs:        # any Git directory, bare ones too
            commits = _git_as_owner(repo, 'rev-list', '--no-walk', '--all', '--reflog')
        missing = set(commits)
        if len(missing) > 2000:
            return f'{repo}: too many commits to check.'
        for checkout in checkouts:
            if not missing:
                break
            ids = sorted(missing)
            try:
                known = set(_git_as_owner(checkout, 'rev-list', '--no-walk', '--ignore-missing', *ids))
                loose = set(_git_as_owner(checkout, 'rev-list', '--ignore-missing', *ids,
                                          '--not', '--single-worktree', '--all'))
            except subprocess.CalledProcessError:
                continue                # an unreadable checkout proves nothing
            missing -= known - loose
        if missing:
            return f'{repo}: {len(missing)} commits exist in no checkout.'
    return ''


def _claude_record_dirs(state_root: pathlib.Path) -> tuple[list[pathlib.Path], list[pathlib.Path]]:
    """The folders with live session records, and the Orca profile homes."""
    profiles = state_root.parents[2] / '.config/orca/claude-profiles'
    homes = [profile / 'home' for profile in sorted(profiles.iterdir())] if profiles.is_dir() else []
    return [state_root / 'sessions', *(home / 'sessions' for home in homes if (home / 'sessions').is_dir())], homes


def _claude_sessions_now(target_uid: int, proc: pathlib.Path | None, state_dir: pathlib.Path | None) -> object:
    """What decides which sessions are live, cheap enough to compare before every removal; never equal when unreadable."""
    proc_root = PROC if proc is None else pathlib.Path(proc)
    state_root = (pathlib.Path(state_dir) if state_dir is not None
                  else pathlib.Path(pwd.getpwuid(target_uid).pw_dir) / '.local/state/claude')
    found = set()
    try:
        for entry in proc_root.iterdir():
            if entry.name.isdigit():
                try:
                    if (entry / 'comm').read_text().strip() == 'claude':
                        found.add((entry.name, (entry / 'stat').read_text().rsplit(')', 1)[1].split()[19]))
                except (FileNotFoundError, ProcessLookupError):
                    continue
        if state_root.is_dir():
            for folder in _claude_record_dirs(state_root)[0]:
                for item in folder.glob('*.json'):
                    if (proc_root / item.stem).exists():
                        doc = json.loads(_read_owned_regular_bytes(item, target_uid, limit=65536))
                        found.add((str(item), str(doc.get('sessionId')), str(doc.get('procStart'))))
    except (OSError, ValueError, IndexError, AttributeError):
        return object()
    return found


_LOOKS_IN_A_ROW = 20                    # failed looks at the live sessions before a round ends; about 2.5 minutes
_LOOKS_FAILED = f'The look at the live sessions failed {_LOOKS_IN_A_ROW} times in a row, so this round ended.'
_pause = time.sleep


class _LooksFailed(Exception):
    """The live sessions could not be told, again and again: nothing more may go in this round."""


def _prune_claude_sessions(claude_dir: pathlib.Path, claude_info: os.stat_result, now_ts: float,
                           target_uid: int, open_paths: set[str], mounts: set[str], root_dev: int, *,
                           apply: bool, report: dict, proc: pathlib.Path | None = None,
                           claude_state_dir: pathlib.Path | None = None,
                           idle_s: float = TMP_MAX_AGE_S, read_open=None, orca_start=None) -> int:
    """Prune ended sessions' idle folders: `s/<scratch>` and `<project>/<session id>` under a `claude-<uid>` directory."""
    freed = 0
    if any(_LOOKS_FAILED in row['reason'] for row in report['kept']):
        return freed                    # the round ended at the other place already
    with ExitStack() as directories:
        try:
            tmp_fd = os.open(claude_dir.parent, _DIRECTORY_READ_FLAGS)
            directories.callback(os.close, tmp_fd)
            claude_fd = os.open(claude_dir.name, _DIRECTORY_READ_FLAGS, dir_fd=tmp_fd)
            directories.callback(os.close, claude_fd)
            cinfo = os.fstat(claude_fd)
            if cinfo.st_uid != target_uid or not os.path.samestat(cinfo, claude_info):
                return 0
            groups = [name for name in sorted(os.listdir(claude_fd)) if name == 's' or name.startswith('-')]
        except OSError:
            return 0
        live, known = None, {}
        started = orca_start() if orca_start else 0.0
        if started is None:
            report['kept'].append({'path': str(claude_dir / 's'), 'reason': 'Orca is not running, or its start is unknown. '
                                   'Keeping Claude session scratch dirs.'})
            return freed

        def lookup():
            seen, sessions = _claude_sessions_now(target_uid, proc, claude_state_dir), set()
            scratch, ok, reason = _discover_live_claude_session_dirs(
                target_uid, proc=proc, claude_state_dir=claude_state_dir, session_ids=sessions, known=known)
            return {'seen': seen, 'scratch': scratch, 'sessions': sessions, 'reason': '' if ok else reason or 'Unknown.'}

        def look():
            """The live sessions. A failed look (a session that just starts) is repeated, with a growing pause."""
            for failed in range(1, _LOOKS_IN_A_ROW + 1):
                found = lookup()
                if not found['reason']:
                    return found
                if failed < _LOOKS_IN_A_ROW:
                    _pause(min(failed, 10))
            raise _LooksFailed(f"{found['reason']} {_LOOKS_FAILED} Keeping Claude session scratch dirs.")

        for group in groups:
            group_dir = claude_dir / group
            try:
                group_fd = os.open(group, _DIRECTORY_READ_FLAGS, dir_fd=claude_fd)
            except OSError:
                continue
            directories.callback(os.close, group_fd)
            ginfo = os.fstat(group_fd)
            if ginfo.st_uid != target_uid or ginfo.st_dev != root_dev or _overlaps(group_dir, mounts):
                continue
            try:
                names = sorted(name for name in os.listdir(group_fd)
                               if group == 's' or _CLAUDE_SESSION_UUID_RE.fullmatch(name))
            except OSError:
                continue
            if not names:
                continue
            if live is None:
                try:
                    live = look()
                except _LooksFailed as error:
                    report['kept'].append({'path': str(claude_dir / 's'), 'reason': str(error)})
                    return freed
            kind = 'scratch' if group == 's' else 'sessions'

            def ended_now(name):
                """Directly before a removal: the open files, or the reason why the folder stays."""
                nonlocal live
                earlier = live
                for _ in range(3):
                    if live['seen'] == _claude_sessions_now(target_uid, proc, claude_state_dir):
                        break
                    live = look()
                else:
                    return 'The live sessions changed during three looks in a row.'
                if name in live[kind]:
                    return 'Its session is live again.'
                if live is not earlier:         # a look can wait minutes: a branch that held its commits may be gone
                    try:
                        unsaved = _unsaved_work(group_dir / name, _checkouts(target_uid, claude_state_dir))
                    except (OSError, ValueError, IndexError, KeyError, subprocess.SubprocessError) as error:
                        return f'Directory inspection failed ({type(error).__name__}).'
                    if unsaved:
                        return 'Unsaved work in ' + unsaved
                if orca_start and orca_start() != started:      # read last: seats it stopped look ended
                    return 'Orca stopped or started during this round; its seats may come back.'
                paths, ok, why = (open_paths, True, '') if read_open is None else read_open()
                return paths if ok else why or 'The open files could not be read.'

            before = report['bytes_removed']
            try:
                _prune_session_group(
                    group_dir, group_fd, ginfo, names, live[kind], ended_now=ended_now,
                    parents_unchanged=lambda: (
                        os.path.samestat(cinfo, os.lstat(claude_dir.name, dir_fd=tmp_fd))
                        and os.path.samestat(ginfo, os.lstat(group, dir_fd=claude_fd))),
                    walk_args=dict(target_uid=target_uid, root_dev=root_dev, stale_before=now_ts - idle_s,
                                   open_paths=open_paths, mounts=mounts),
                    idle_s=idle_s, apply=apply, report=report, claude_state_dir=claude_state_dir,
                    waiting_since=started if now_ts - started < TMP_MAX_AGE_S else None)
            except _LooksFailed as error:
                report['kept'].append({'path': str(claude_dir / 's'), 'reason': str(error)})
                return freed + report['bytes_removed'] - before
            freed += report['bytes_removed'] - before
    return freed


def _checkouts(target_uid: int, claude_state_dir: pathlib.Path | None) -> list[pathlib.Path]:
    home = (pathlib.Path(claude_state_dir).parents[2] if claude_state_dir is not None
            else pathlib.Path(pwd.getpwuid(target_uid).pw_dir))
    return sorted(git.parent for git in (home / 'dev').glob('*/.git'))


def _prune_session_group(group_dir: pathlib.Path, group_fd: int, ginfo: os.stat_result, names: list[str],
                         live_ids: set[str], *, ended_now, parents_unchanged, walk_args: dict, idle_s: float,
                         apply: bool, report: dict, claude_state_dir: pathlib.Path | None,
                         waiting_since: float | None = None) -> int:
    freed = 0
    target_uid, open_paths = walk_args['target_uid'], walk_args['open_paths']
    for name in names:
        session_dir = group_dir / name
        try:
            sinfo = os.lstat(name, dir_fd=group_fd)
        except OSError:
            continue
        if sinfo.st_uid != target_uid:
            continue
        if not stat.S_ISDIR(sinfo.st_mode):
            report['kept'].append({'path': str(session_dir), 'reason': 'Non-directory Claude session entry kept.'})
            continue
        if name in live_ids:
            report['kept'].append({'path': str(session_dir), 'reason': 'Belongs to a live Claude session.'})
            continue
        try:
            resolved = session_dir.resolve()
        except OSError:
            resolved = session_dir
        if resolved != session_dir and _overlaps(resolved, open_paths):
            report['kept'].append({'path': str(session_dir), 'reason': 'Held open by a live process.'})
            continue
        try:
            sess_fd = os.open(name, _DIRECTORY_READ_FLAGS, dir_fd=group_fd)
        except OSError:
            continue
        try:
            finfo = os.fstat(sess_fd)
            if not os.path.samestat(finfo, sinfo):
                report['kept'].append({'path': str(session_dir), 'reason': 'Claude session dir changed during inspection; kept.'})
                continue
            # Preflight the entire tree before any mutation, then recheck entries as they are removed.
            try:
                size, entries = _walk_claude_scratchpad(group_fd, sess_fd, session_dir, **walk_args)
                unsaved = _unsaved_work(session_dir, _checkouts(target_uid, claude_state_dir))
            except ValueError as error:
                report['kept'].append({'path': str(session_dir), 'reason': str(error)})
                continue
            except (OSError, RecursionError, IndexError, KeyError, subprocess.SubprocessError) as error:
                report['kept'].append({
                    'path': str(session_dir), 'reason': f'Directory inspection failed ({type(error).__name__}).',
                })
                continue
            if waiting_since is not None:
                try:                    # it stops at the first entry changed since then
                    _walk_claude_scratchpad(group_fd, sess_fd, session_dir, **{**walk_args, 'stale_before': waiting_since})
                except ValueError:
                    pass
                else:
                    report['kept'].append({'path': str(session_dir),
                                           'reason': "Last used before Orca's last start; its seat may still come back."})
                    continue
            if unsaved:
                report['kept'].append({'path': str(session_dir), 'reason': 'Unsaved work in ' + unsaved})
                continue
            row = {
                'path': str(session_dir), 'bytes': size, 'entries': entries,
                'reason': f'Stale ended Claude session scratch dir (>{idle_s / 3600:g}h).',
            }
            if not apply:
                report['would_remove'].append(row)
                continue
            if not parents_unchanged():
                raise ValueError('Claude session directory parents changed during inspection.')
            fresh = ended_now(name)
            if isinstance(fresh, str):
                report['kept'].append({'path': str(session_dir), 'reason': fresh})
                continue
            try:
                _walk_claude_scratchpad(group_fd, sess_fd, session_dir, **{**walk_args, 'open_paths': fresh})
            except ValueError as error:
                report['kept'].append({'path': str(session_dir), 'reason': str(error)})
                continue
            _walk_claude_scratchpad(group_fd, sess_fd, session_dir, remove=True, **{**walk_args, 'open_paths': fresh})
            report['removed'].append(row)
            report['bytes_removed'] += size
            freed += size
        except (OSError, ValueError, RecursionError) as error:
            _block(report, session_dir, 'Removal failed: ' + type(error).__name__)
        finally:
            os.close(sess_fd)
    return freed


def _orca_start(runner=None) -> float | None:
    """When the running Orca started; None when it does not run or cannot say."""
    argv = ['/usr/bin/systemctl', 'show', '--property=ActiveState,ActiveEnterTimestamp', '--timestamp=unix',
            'orca-serve.service']
    try:
        if runner is not None:
            rc, out = runner(argv)
        else:
            done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
            rc, out = done.returncode, done.stdout
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    start = re.search(r'^ActiveEnterTimestamp=@([1-9][0-9]*)$', out, re.M)
    return float(start[1]) if rc == 0 and start and 'ActiveState=active' in out.splitlines() else None


def _owner_uid(username: str = 'j3w1') -> int:
    return pwd.getpwnam(username).pw_uid


def prune_tmp(*, tmp_dir=None, owner_uid: int | None = None, now=None, apply: bool = True,
              open_paths_runner=None, mounts_reader=None,
              node_compile_cache_max_bytes: int = NODE_COMPILE_CACHE_MAX_BYTES,
              node_compile_cache_max_files: int = NODE_COMPILE_CACHE_MAX_FILES,
              proc=None, claude_state_dir=None, claude_base=None,
              claude_idle_s: float = TMP_MAX_AGE_S, orca_start=None) -> dict:
    """Prune `owner_uid`-owned top-level `/tmp` items (>24h, not open, not mounted) and cap `node-compile-cache`.

    Ended Claude sessions' folders go after `claude_idle_s`, in /tmp and in `claude_base` (their place on disk).
    A seat that sleeps or is owed after an Orca restart has no process: a folder last changed before `orca_start()`
    stays until a day after it, and none goes when that is None or changes during the run."""
    report = _report()
    areas = {'tmp': 0, 'node_compile_cache': 0}
    report['areas'] = areas
    now_ts = time.time() if now is None else float(now)
    target_uid = os.geteuid() if owner_uid is None else int(owner_uid)
    tmp_path = pathlib.Path(tmp_dir) if tmp_dir is not None else pathlib.Path('/tmp')
    if not tmp_path.is_dir() or tmp_path.is_symlink():
        return report
    try:
        root_dev = tmp_path.lstat().st_dev
    except OSError as error:
        return _block(report, tmp_path, f'/tmp stat failed ({type(error).__name__}); keeping /tmp entries.')
    try:
        mounts = _mounts() if mounts_reader is None else set(mounts_reader())
    except Exception as error:
        return _block(report, tmp_path, f'Mount inventory failed ({type(error).__name__}); keeping /tmp entries.')
    def read_open():
        return _discover_open_paths(open_paths_runner=open_paths_runner, proc=proc)

    open_paths, open_ok, open_reason = read_open()
    if not open_ok:
        return _block(report, tmp_path, open_reason + ' Keeping /tmp entries.')
    for entry in sorted(tmp_path.iterdir()):
        try:
            info = entry.lstat()
        except OSError:
            continue
        if info.st_uid != target_uid:
            continue
        if stat.S_ISLNK(info.st_mode) or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
            report['kept'].append({'path': str(entry), 'reason': 'Non-regular/dir /tmp entry (socket, FIFO or symlink) kept.'})
            continue
        if _is_protected_tmp_name(entry.name):
            report['kept'].append({'path': str(entry), 'reason': 'Lock or socket file in /tmp.'})
            continue
        if entry.name.startswith(_TMP_PROTECTED_PREFIXES):
            if entry.name == f'claude-{target_uid}' and stat.S_ISDIR(info.st_mode):
                if info.st_dev != root_dev or _overlaps(entry, mounts):
                    report['kept'].append({'path': str(entry), 'reason': 'Mounted or cross-filesystem /tmp entry kept.'})
                    continue
                areas['tmp'] += _prune_claude_sessions(
                    entry,
                    info,
                    now_ts,
                    target_uid,
                    open_paths,
                    mounts,
                    root_dev,
                    apply=apply,
                    report=report,
                    proc=proc,
                    claude_state_dir=claude_state_dir,
                    idle_s=claude_idle_s,
                    read_open=read_open,
                    orca_start=orca_start,
                )
            report['kept'].append({'path': str(entry), 'reason': 'Protected session or runtime /tmp entry kept.'})
            continue
        if info.st_dev != root_dev or _overlaps(entry, mounts):
            report['kept'].append({'path': str(entry), 'reason': 'Mounted or cross-filesystem /tmp entry kept.'})
            continue
        if entry.name == 'node-compile-cache' and stat.S_ISDIR(info.st_mode):
            areas['node_compile_cache'] += _prune_node_compile_cache(
                entry,
                open_paths,
                mounts,
                root_dev,
                target_uid=target_uid,
                max_bytes=node_compile_cache_max_bytes,
                max_files=node_compile_cache_max_files,
                apply=apply,
                report=report,
            )
            continue
        if now_ts - info.st_mtime < TMP_MAX_AGE_S:
            continue
        if (info.st_dev, info.st_ino) in open_paths or _overlaps(entry, open_paths):
            report['kept'].append({'path': str(entry), 'reason': 'Held open by a live process.'})
            continue
        try:
            resolved = entry.resolve()
        except OSError:
            resolved = entry
        if resolved != entry and _overlaps(resolved, open_paths):
            report['kept'].append({'path': str(entry), 'reason': 'Held open by a live process.'})
            continue
        if stat.S_ISDIR(info.st_mode):
            safe, why = _tmp_dir_safe_to_prune(entry, now_ts, target_uid, TMP_MAX_AGE_S, open_paths, mounts, root_dev)
            if not safe:
                report['kept'].append({'path': str(entry), 'reason': why})
                continue
        size = _entry_bytes(entry)
        if not apply:
            report['would_remove'].append({'path': str(entry), 'bytes': size, 'reason': 'Stale user-owned /tmp item (>24h).'})
            continue
        try:
            _remove_user_entry(entry)
            report['removed'].append({'path': str(entry), 'bytes': size, 'reason': 'Stale user-owned /tmp item (>24h).'})
            report['bytes_removed'] += size
            areas['tmp'] += size
        except (OSError, ValueError) as error:
            _block(report, entry, 'Removal failed: ' + type(error).__name__)
    if claude_base is not None:
        folder = pathlib.Path(claude_base) / f'claude-{target_uid}'
        try:
            info = folder.lstat()
        except FileNotFoundError:
            return report
        except OSError as error:
            return _block(report, folder, f'Claude scratch stat failed ({type(error).__name__}).')
        if stat.S_ISDIR(info.st_mode) and info.st_uid == target_uid and not _overlaps(folder, mounts):
            areas['claude_scratch'] = _prune_claude_sessions(
                folder, info, now_ts, target_uid, open_paths, mounts, info.st_dev, apply=apply, report=report,
                proc=proc, claude_state_dir=claude_state_dir, idle_s=claude_idle_s, read_open=read_open,
                orca_start=orca_start)
    return report


def _prune_closed_task_caches(home_path: pathlib.Path, *, open_set: set[tuple[str, str]], open_known: bool,
                              active_worktrees, safe_remove, report: dict) -> int:
    """Remove `~/.cache/om/tasks/<repo>/<task>` scratch whose task is closed and has no worktree."""
    before = report['bytes_removed']
    tasks_cache = home_path / '.cache/om/tasks'
    if tasks_cache.is_dir() and not tasks_cache.is_symlink():
        active_wt_set = set(active_worktrees) if active_worktrees is not None else None
        for repo_dir in sorted(tasks_cache.iterdir()):
            if repo_dir.is_symlink() or not repo_dir.is_dir():
                continue
            for task_dir in sorted(repo_dir.iterdir()):
                if task_dir.is_symlink() or not task_dir.is_dir():
                    continue
                key = (repo_dir.name, task_dir.name)
                if not open_known:
                    report['kept'].append({'path': str(task_dir), 'reason': 'Pod state unreadable; keeping task cache.'})
                    continue
                if key in open_set:
                    report['kept'].append({'path': str(task_dir), 'reason': 'Open Pod objective references task.'})
                    continue
                wt_exists = (key in active_wt_set) if active_wt_set is not None else (
                    home_path / 'worktrees' / repo_dir.name / task_dir.name
                ).exists()
                if wt_exists:
                    report['kept'].append({'path': str(task_dir), 'reason': 'Active worktree exists for task.'})
                    continue
                safe_remove(task_dir, 'Orphaned task cache (no worktree or open objective).')
    return report['bytes_removed'] - before


def daily_user_hygiene(*, home=None, tmp_dir=None, now=None, apply: bool = True,
                       active_worktrees=None, open_objectives=None,
                       referenced_transcripts=None, keep_installers: int = INSTALLER_KEEP_PER_TOOL,
                       pod_runner=None, open_paths_runner=None, mounts_reader=None,
                       gate_lock=None, browser_test_checker=None, include_tmp: bool = True,
                       node_compile_cache_max_bytes: int = NODE_COMPILE_CACHE_MAX_BYTES) -> dict:
    """Safe `User=j3w1` daily allow-list hygiene (FB-14, #1269).

    Allow-list ONLY:
      1. `~/.local/state/om/installers/<tool>/*` (keep newest 2 per tool)
      2. `~/.cache/om/tasks/<repo>/<task>` (only when no worktree, no open Pod objective,
         gate lock is free, and no browser test runs)
      3. Named dead/one-off caches under `~/.cache/` (>7d)
      4. Optional `/tmp` prune (`include_tmp=True`; in production runs under root in `om-root-hygiene.service`)
      5. Unreferenced transcripts (>30d) under `~/.local/state/{claude/projects,codex/sessions}`

    NEVER touches: `~/evidence`, `~/archive`, `~/.config/orca`, `~/.local/state/pod`,
    active/dirty worktrees, open Pod objectives, referenced transcripts, or anything not owned by `os.geteuid()`.
    """
    report = _report()
    areas = {
        'installers': 0,
        'tasks': 0,
        'one_off_caches': 0,
        'tmp': 0,
        'node_compile_cache': 0,
        'transcripts': 0,
    }
    now_ts = time.time() if now is None else float(now)
    my_uid = os.geteuid()
    home_path = pathlib.Path(home) if home is not None else pathlib.Path.home()
    tmp_path = pathlib.Path(tmp_dir) if tmp_dir is not None else pathlib.Path('/tmp')

    def _safe_remove_or_plan(entry: pathlib.Path, reason: str, area: str = '') -> None:
        try:
            info = entry.lstat()
        except OSError:
            return
        if stat.S_ISLNK(info.st_mode):
            report['kept'].append({'path': str(entry), 'reason': 'Symlink never removed.'})
            return
        if info.st_uid != my_uid:
            report['kept'].append({'path': str(entry), 'reason': 'Not owned by current user.'})
            return
        if _is_protected_user_path(entry, home_path):
            _block(report, entry, 'Protected user path; never removed.')
            return
        size = _entry_bytes(entry)
        if not apply:
            report['would_remove'].append({'path': str(entry), 'bytes': size, 'reason': reason})
            return
        try:
            _remove_user_entry(entry)
            report['removed'].append({'path': str(entry), 'bytes': size, 'reason': reason})
            report['bytes_removed'] += size
            if area in areas:
                areas[area] += size
        except (OSError, ValueError) as error:
            _block(report, entry, 'Removal failed: ' + type(error).__name__)

    # 1. ~/.local/state/om/installers/<tool>/* (keep newest 2 per tool)
    installers_root = home_path / '.local/state/om/installers'
    if installers_root.is_dir() and not installers_root.is_symlink():
        for tool_dir in sorted(installers_root.iterdir()):
            try:
                tinfo = tool_dir.lstat()
            except OSError:
                continue
            if stat.S_ISLNK(tinfo.st_mode) or not stat.S_ISDIR(tinfo.st_mode) or tinfo.st_uid != my_uid:
                continue
            items = []
            for child in tool_dir.iterdir():
                try:
                    cinfo = child.lstat()
                except OSError:
                    continue
                if stat.S_ISLNK(cinfo.st_mode) or cinfo.st_uid != my_uid:
                    report['kept'].append({'path': str(child), 'reason': 'Symlink or foreign-owned installer entry.'})
                    continue
                items.append((cinfo.st_mtime_ns, child.name, child))
            items.sort(key=lambda row: (row[0], row[1]), reverse=True)
            keep_n = max(0, int(keep_installers))
            for idx, (_, _, child) in enumerate(items):
                if idx < keep_n:
                    report['kept'].append({'path': str(child), 'reason': f'Within newest {keep_n} for {tool_dir.name}.'})
                else:
                    _safe_remove_or_plan(child, f'Stale installer artifact for {tool_dir.name}.', 'installers')

    # Read-only Pod state discovery via `pod status --all --json` (shared by #2 and #5)
    need_pod = open_objectives is None or referenced_transcripts is None
    if need_pod:
        discovered_open, discovered_tokens, pod_ok = _discover_open_pod_objectives(home_path, pod_runner=pod_runner)
    else:
        discovered_open, discovered_tokens, pod_ok = set(), set(), True
    open_set = set(open_objectives) if open_objectives is not None else discovered_open
    open_known = open_objectives is not None or pod_ok

    # 2. ~/.cache/om/tasks/<repo>/<task> (only when gate lock is free, no browser test runs,
    #    no worktree & no open Pod objective)
    tasks_cache = home_path / '.cache/om/tasks'
    if tasks_cache.is_dir() and not tasks_cache.is_symlink():
        lock_path = (pathlib.Path(gate_lock) if gate_lock is not None
                     else pathlib.Path(os.environ.get('OM_FULL_GATE_LOCK') or str(GATE_LOCK_DEFAULT)))
        with _hold_gate_lock(lock_path) as (lock_ok, lock_reason):
            if not lock_ok:
                report['kept'].append({'path': str(tasks_cache), 'reason': lock_reason})
            else:
                browser_running = _browser_test_running() if browser_test_checker is None else bool(browser_test_checker())
                if browser_running:
                    report['kept'].append({'path': str(tasks_cache), 'reason': 'Browser test is running; keeping task cache.'})
                else:
                    areas['tasks'] += _prune_closed_task_caches(
                        home_path,
                        open_set=open_set,
                        open_known=open_known,
                        active_worktrees=active_worktrees,
                        safe_remove=lambda p, rsn: _safe_remove_or_plan(p, rsn),
                        report=report,
                    )

    # 3. Named dead/one-off caches under ~/.cache/ (>7d)
    cache_root = home_path / '.cache'
    if cache_root.is_dir() and not cache_root.is_symlink():
        for rel in NAMED_ONE_OFF_CACHES:
            target_dir = cache_root / rel
            if not target_dir.is_dir() or target_dir.is_symlink():
                continue
            for entry in sorted(target_dir.iterdir()):
                try:
                    info = entry.lstat()
                except OSError:
                    continue
                if now_ts - info.st_mtime < ONE_OFF_CACHE_MAX_AGE_S:
                    report['kept'].append({'path': str(entry), 'reason': 'Recent one-off cache entry.'})
                    continue
                _safe_remove_or_plan(entry, f'Stale one-off cache under {rel}.', 'one_off_caches')

    # 4. /tmp prune (when enabled; in production runs under root in om-root-hygiene.service).
    if include_tmp:
        tmp_rep = prune_tmp(
            tmp_dir=tmp_path,
            owner_uid=my_uid,
            now=now_ts,
            apply=apply,
            open_paths_runner=open_paths_runner,
            mounts_reader=mounts_reader,
            node_compile_cache_max_bytes=node_compile_cache_max_bytes,
            claude_state_dir=home_path / '.local/state/claude',
        )
        for key in ('kept', 'removed', 'would_remove', 'blocked'):
            report[key].extend(tmp_rep[key])
        report['bytes_removed'] += tmp_rep['bytes_removed']
        areas['tmp'] += tmp_rep['areas']['tmp']
        areas['node_compile_cache'] += tmp_rep['areas']['node_compile_cache']

    # 5. Unreferenced transcripts (>30d) under ~/.local/state/{claude/projects,codex/sessions}
    # Never touches ~/.config/orca or any transcript referenced by a role record or open Pod objective.
    if referenced_transcripts is not None:
        ref_tokens = {str(item) for item in referenced_transcripts}
        refs_known = True
    else:
        ref_tokens = discovered_tokens
        refs_known = pod_ok
    transcript_roots = (
        home_path / '.local/state/claude/projects',
        home_path / '.local/state/codex/sessions',
    )
    for troot in transcript_roots:
        if not troot.is_dir() or troot.is_symlink():
            continue
        for item in sorted(troot.rglob('*.jsonl')):
            try:
                info = item.lstat()
            except OSError:
                continue
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_uid != my_uid:
                continue
            if now_ts - info.st_mtime < TRANSCRIPT_MAX_AGE_S:
                continue
            if not refs_known:
                report['kept'].append({'path': str(item), 'reason': 'Transcript references unverifiable; kept.'})
                continue
            item_str = str(item)
            if item_str in ref_tokens or any(tok and (tok in item.name or tok == item_str) for tok in ref_tokens):
                report['kept'].append({'path': str(item), 'reason': 'Referenced by role record or open objective.'})
                continue
            _safe_remove_or_plan(item, 'Unreferenced transcript older than 30d.', 'transcripts')

    report['areas'] = areas
    return report


@contextmanager
def _hold_gate_lock(lock_path: pathlib.Path):
    """Acquire and hold the host full-gate lock (non-blocking) for the entire cleanup duration."""
    fd = None
    try:
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644)
        except PermissionError:
            fd = os.open(lock_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as error:
        yield False, f'Gate lock unreadable ({type(error).__name__}); skipping cache prune.'
        return
    locked = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError as error:
            if error.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                yield False, 'Gate lock is held; skipping cache prune.'
            else:
                yield False, f'Gate lock check failed ({type(error).__name__}); skipping cache prune.'
            return
        yield True, ''
    finally:
        if locked:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def _browser_test_running() -> bool:
    """Return True if a browser/Playwright test process is running, or if /proc cannot be read."""
    my_pid = str(os.getpid())
    try:
        entries = list(PROC.iterdir())
    except OSError:
        return True
    for proc in entries:
        if not proc.name.isdigit() or proc.name == my_pid:
            continue
        try:
            stat_text = (proc / 'stat').read_text().rsplit(')', 1)[1].split()
            if stat_text and stat_text[0] == 'Z':
                continue
            cmdline = (proc / 'cmdline').read_bytes().replace(b'\x00', b' ').decode('utf-8', 'replace').lower()
        except FileNotFoundError:
            continue
        except OSError:
            continue
        if any(marker in cmdline for marker in ('ms-playwright', 'chromium_headless_shell', 'test_browser', 'playwright')):
            return True
    return False


def _default_cache_cmd_runner(argv: list[str]) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, timeout=300)
        return proc.returncode, proc.stdout, proc.stderr
    except (OSError, subprocess.TimeoutExpired) as error:
        return 1, '', str(error)


def _playwright_used_versions(pw_root: pathlib.Path) -> tuple[set[str], bool]:
    """Read Playwright `.links/*` -> `browsers.json` to find actively referenced browser directories.

    Fails closed (`ok=False`) on any unreadable/non-regular/empty link or malformed manifest shape.
    """
    links_dir = pw_root / '.links'
    if not links_dir.is_dir() or links_dir.is_symlink():
        return set(), False
    used: set[str] = set()
    try:
        link_files = sorted(links_dir.iterdir())
    except OSError:
        return set(), False
    for link_file in link_files:
        try:
            linfo = link_file.lstat()
            if stat.S_ISLNK(linfo.st_mode) or not stat.S_ISREG(linfo.st_mode):
                return set(), False
            target_text = link_file.read_text(encoding='utf-8').strip()
        except OSError:
            return set(), False
        if not target_text or not target_text.startswith('/'):
            return set(), False
        target = pathlib.Path(target_text)
        if not target.exists():
            continue  # Stale link to removed worktree or npx cache
        browsers_json = target / 'browsers.json'
        try:
            data = json.loads(browsers_json.read_text(encoding='utf-8'))
            if not isinstance(data, dict):
                return set(), False
            browsers = data.get('browsers')
            if not isinstance(browsers, list):
                return set(), False
        except (OSError, ValueError, TypeError):
            return set(), False
        for item in browsers:
            if not isinstance(item, dict):
                return set(), False
            name, rev = item.get('name'), item.get('revision')
            if not (isinstance(name, str) and name and isinstance(rev, str) and rev):
                return set(), False
            used.add(f'{name}-{rev}')
            used.add(f"{name.replace('-', '_')}-{rev}")
    return used, True


def weekly_cache_hygiene(*, home=None, now=None, apply: bool = True, gate_lock=None,
                         active_worktrees=None, open_objectives=None, pod_runner=None,
                         browser_test_checker=None, cmd_runner=None) -> dict:
    """Weekly cache prune (#1269): holds the gate lock and verifies no browser test runs throughout.

    1. Prune npm (`npm cache verify`) and pnpm (`pnpm store prune`) to their own tools' limits.
    2. Delete unused Playwright browser versions under `~/.cache/ms-playwright`.
    3. Delete `~/.cache/*-validation.*` (and `*-validation-*`) older than 7 days.
    4. Delete `~/.cache/om/tasks/<repo>/<task>` scratch whose task is closed.
    """
    report = _report()
    areas = {
        'npm': 0,
        'pnpm': 0,
        'playwright': 0,
        'validation_caches': 0,
        'tasks': 0,
    }
    report['areas'] = areas
    report['skipped'] = None
    now_ts = time.time() if now is None else float(now)
    my_uid = os.geteuid()
    home_path = pathlib.Path(home) if home is not None else pathlib.Path.home()
    cache_root = home_path / '.cache'

    lock_path = (pathlib.Path(gate_lock) if gate_lock is not None
                 else pathlib.Path(os.environ.get('OM_FULL_GATE_LOCK') or str(GATE_LOCK_DEFAULT)))
    with _hold_gate_lock(lock_path) as (lock_ok, lock_reason):
        if not lock_ok:
            report['skipped'] = 'gate_lock_held'
            return _block(report, lock_path, lock_reason)

        browser_running = _browser_test_running() if browser_test_checker is None else bool(browser_test_checker())
        if browser_running:
            report['skipped'] = 'browser_test_running'
            return _block(report, cache_root, 'Browser test is running; skipping cache prune.')

        def _safe_remove_or_plan(entry: pathlib.Path, reason: str, area: str = '') -> None:
            try:
                info = entry.lstat()
            except OSError:
                return
            if stat.S_ISLNK(info.st_mode):
                report['kept'].append({'path': str(entry), 'reason': 'Symlink never removed.'})
                return
            if info.st_uid != my_uid:
                report['kept'].append({'path': str(entry), 'reason': 'Not owned by current user.'})
                return
            if _is_protected_user_path(entry, home_path):
                _block(report, entry, 'Protected user path; never removed.')
                return
            size = _entry_bytes(entry)
            if not apply:
                report['would_remove'].append({'path': str(entry), 'bytes': size, 'reason': reason})
                return
            try:
                _remove_user_entry(entry)
                report['removed'].append({'path': str(entry), 'bytes': size, 'reason': reason})
                report['bytes_removed'] += size
                if area in areas:
                    areas[area] += size
            except (OSError, ValueError) as error:
                _block(report, entry, 'Removal failed: ' + type(error).__name__)

        # 1. Prune npm / pnpm using their own tools' limits.
        runner = _default_cache_cmd_runner if cmd_runner is None else cmd_runner
        for area, tool, argv, cache_sub in (
            ('npm', 'npm', ['npm', 'cache', 'verify'], cache_root / 'npm'),
            ('pnpm', 'pnpm', ['pnpm', 'store', 'prune'], cache_root / 'pnpm'),
        ):
            if not cache_sub.is_dir() or cache_sub.is_symlink():
                continue
            if cmd_runner is None and shutil.which(tool) is None:
                report['kept'].append({'path': str(cache_sub), 'reason': f'{tool} not installed.'})
                continue
            if not apply:
                report['would_remove'].append({'path': str(cache_sub), 'bytes': 0, 'reason': f"Would run {' '.join(argv)}."})
                continue
            before_bytes = _entry_bytes(cache_sub)
            rc, _, err = runner(argv)
            if rc != 0:
                _block(report, cache_sub, f"{' '.join(argv)} failed (rc={rc}): {err[:160]}")
                continue
            after_bytes = _entry_bytes(cache_sub)
            freed = max(0, before_bytes - after_bytes)
            areas[area] += freed
            report['bytes_removed'] += freed
            report['removed'].append({'path': str(cache_sub), 'bytes': freed, 'reason': f"Pruned via {' '.join(argv)}."})

        # 2. Delete unused Playwright browser versions under ~/.cache/ms-playwright.
        pw_root = cache_root / 'ms-playwright'
        if pw_root.is_dir() and not pw_root.is_symlink():
            used_versions, pw_ok = _playwright_used_versions(pw_root)
            if not pw_ok:
                report['kept'].append({'path': str(pw_root), 'reason': 'Playwright links unreadable; keeping browser caches.'})
            else:
                for entry in sorted(pw_root.iterdir()):
                    if entry.name == '.links' or entry.is_symlink() or not entry.is_dir():
                        continue
                    if not _PLAYWRIGHT_BROWSER_RE.fullmatch(entry.name):
                        report['kept'].append({'path': str(entry), 'reason': 'Unrecognized ms-playwright entry kept.'})
                        continue
                    if entry.name in used_versions:
                        report['kept'].append({'path': str(entry), 'reason': 'Referenced by installed playwright-core.'})
                        continue
                    _safe_remove_or_plan(entry, 'Unused Playwright browser version.', 'playwright')

        # 3. Delete ~/.cache/*-validation.* (and *-validation-*) older than 7 days.
        if cache_root.is_dir() and not cache_root.is_symlink():
            for entry in sorted(cache_root.iterdir()):
                if not _VALIDATION_CACHE_RE.fullmatch(entry.name):
                    continue
                try:
                    info = entry.lstat()
                except OSError:
                    continue
                if stat.S_ISLNK(info.st_mode) or info.st_uid != my_uid:
                    continue
                if now_ts - info.st_mtime < ONE_OFF_CACHE_MAX_AGE_S:
                    report['kept'].append({'path': str(entry), 'reason': 'Recent validation cache (<7d).'})
                    continue
                _safe_remove_or_plan(entry, 'Stale validation cache (>7d).', 'validation_caches')

        # 4. Delete ~/.cache/om/tasks/<repo>/<task> scratch whose task is closed.
        if open_objectives is not None:
            open_set, open_known = set(open_objectives), True
        else:
            open_set, _, open_known = _discover_open_pod_objectives(home_path, pod_runner=pod_runner)
        areas['tasks'] += _prune_closed_task_caches(
            home_path,
            open_set=open_set,
            open_known=open_known,
            active_worktrees=active_worktrees,
            safe_remove=lambda p, rsn: _safe_remove_or_plan(p, rsn),
            report=report,
        )

    return report


def maybe_weekly_cache_hygiene(*, home=None, now=None, apply: bool = True, force: bool = False,
                               interval_s: float = WEEKLY_CACHE_INTERVAL_S, **kwargs) -> dict:
    """Run `weekly_cache_hygiene` when `force=True` or >= `interval_s` since the last recorded run."""
    now_ts = time.time() if now is None else float(now)
    home_path = pathlib.Path(home) if home is not None else pathlib.Path.home()
    stamp_path = home_path / WEEKLY_CACHE_STATE_REL
    if not force and stamp_path.is_file() and not stamp_path.is_symlink():
        try:
            data = json.loads(stamp_path.read_text(encoding='utf-8'))
            last_run = float(data.get('last_run', 0))
            if last_run > 0 and now_ts - last_run < interval_s:
                report = _report()
                report['areas'] = {'npm': 0, 'pnpm': 0, 'playwright': 0, 'validation_caches': 0, 'tasks': 0}
                report['skipped'] = 'not_due'
                return report
        except (OSError, ValueError, TypeError):
            pass
    report = weekly_cache_hygiene(home=home_path, now=now_ts, apply=apply, **kwargs)
    if apply and not report.get('skipped'):
        try:
            stamp_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_stamp = stamp_path.with_suffix('.tmp')
            tmp_stamp.write_text(json.dumps({'last_run': now_ts}) + '\n', encoding='utf-8')
            os.replace(tmp_stamp, stamp_path)
        except OSError:
            pass
    return report


_ROLLBACK_TREE = re.compile(r'(kit|nginx|orca)-([0-9]{19})\Z')
_ROLLBACK_MANAGED = re.compile(r'managed-([0-9]{19})-([0-9a-f]{64})-.+\Z')
_ROLLBACK_OTHER = re.compile(r'(dns|orca-profile|pod-policy|project-names)-(.+)\Z')
_LEADING_NS = re.compile(r'([0-9]{19})(?:[-.].*)?\Z')


def _rollback_identity(entry, info):
    if info.st_uid != ROOT_UID or info.st_mode & 0o022:
        return None
    if stat.S_ISDIR(info.st_mode) and (match := _ROLLBACK_TREE.fullmatch(entry.name)):
        return match[1], int(match[2])
    if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and (match := _ROLLBACK_MANAGED.fullmatch(entry.name)):
        return match[2], int(match[1])
    if (stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)) and (
            match := _ROLLBACK_OTHER.fullmatch(entry.name)):
        ts_match = _LEADING_NS.match(match[2])
        created = int(ts_match[1]) if ts_match else info.st_mtime_ns
        return match[1], created
    # Legacy managed files only identify a basename. Their full path cannot be proved.
    return None


def _has_prefix(directory: pathlib.Path, prefixes: tuple[str, ...]) -> bool:
    with os.scandir(directory) as entries:
        return any(entry.name.startswith(prefixes) for entry in entries)


def _rollback_rows(base, active_since, now, *, role='dev', held_paths=(), installed_parent=None):
    from om_release_lane import rollback_dependencies
    _safe_directory(base)
    protected = rollback_dependencies(base)
    pending_prior = _has_prefix(base, ('.kit-copy-',)) or (
        installed_parent is not None and _has_prefix(installed_parent, ('.om-old-', '.om-stage-'))
    )
    edge = role == 'edge'
    groups = {}
    rows = []
    for entry in sorted(base.iterdir()):
        row = {'path': str(entry), 'reason': 'Unrecognized or unprotected rollback entry.'}
        rows.append(row)
        if str(entry) in held_paths:
            row['reason'] = 'Incomplete rollback removal held; inspect.'
            continue
        info = entry.lstat()
        identity = _rollback_identity(entry, info)
        if identity is None:
            if edge and not entry.name.startswith('release-lane-'):
                row['hold'] = True
            continue
        group, created = identity
        last_write = max(created, info.st_mtime_ns)
        if str(entry) in protected or last_write >= active_since:
            row['reason'] = 'Installed transaction or recovery journal dependency.'
        elif group == 'kit' and pending_prior:
            row['reason'] = 'Prior kit copy is still pinned pending retention.'
        else:
            row['reason'] = ''
        groups.setdefault(group, []).append((created, entry.name, row))
    for group in groups.values():
        newest = sorted(group, reverse=True)
        # Keep the installed release plus one previous backup per path or kind (no age floor).
        # A backup from the accepted transaction normally fills the single slot; older dependencies stay protected.
        keep = 1 if edge else ROLLBACK_KEEP_NEWEST
        for _, _, row in newest[:keep]:
            if not row['reason']:
                row['reason'] = 'Within the newest retained backups for this path or kind.'
        if edge:
            for _, _, row in newest[keep:]:
                if row['reason']:
                    row['hold'] = True
    return rows


def prune_rollbacks(tx, installed, base, *, apply=True, before_edge_removal=None) -> dict:
    """Retain backups after acceptance, with the release transaction lock held."""
    from om_core import LOCKS, RELEASE_FILE, lock

    report = _report()
    ret = getattr(tx, 'rollback_retention', None)
    incomplete = [dict(i) for i in (ret.get('blocked') if isinstance(ret, dict) and isinstance(ret.get('blocked'), list) else ())
                  if isinstance(i, dict) and i.get('incomplete') and i.get('path')]
    try:
        if os.geteuid() != 0:
            return _block(report, base, 'Rollback retention requires root.')
        try:
            _safe_directory(base)
        except FileNotFoundError:
            return report
        if (getattr(tx, 'status', 'complete') != 'complete' or getattr(tx, 'config_reconciled', True) is not True
                or getattr(tx, 'pending_activation_unknown', False)):
            raise ValueError('Release transaction is incomplete, unreconciled, or activation-uncertain.')
        # Route changes use their own lock on edge. Never overlap their rollback writer.
        nginx_lock = lock(LOCKS['edge-nginx'], timeout=0) if tx.role == 'edge' else nullcontext()
        with nginx_lock:
            marker = installed / RELEASE_FILE
            def read_marker(expected=None):
                if expected is not None:
                    _safe_directory(base)
                doc, info = _read_json(marker, with_stat=True)
                if (doc.get('version') != tx.to_version or not tx.manifest_sha256 or doc.get('manifest_digest') != tx.manifest_sha256
                        or (expected is not None and not os.path.samestat(expected, info))):
                    raise ValueError('Installed release transaction could not be identified.')
                return info
            marker_info = read_marker()
            start = datetime.datetime.fromisoformat(tx.started_at)
            if start.tzinfo is None:
                raise ValueError('Release transaction has no timezone.')
            # Promotion writes release.json before the kit backup and managed writes.
            # Its mtime survives same-release retries, even after the status record changes.
            delta = start.astimezone(datetime.timezone.utc) - datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)
            active_since = min(marker_info.st_mtime_ns, (delta.days * 86400 + delta.seconds) * 10**9 + delta.microseconds * 1000)
            now = time.time_ns()
            if not 0 < active_since <= now:
                raise ValueError('Release transaction time is uncertain.')
            incomplete = [i for i in incomplete if pathlib.Path(i['path']).parent != base or not _absent(pathlib.Path(i['path']))]
            refresh = lambda: _rollback_rows(base, active_since, now, role=tx.role,
                                             held_paths={i['path'] for i in incomplete},
                                             installed_parent=installed.parent)
            rows = refresh()
            if all(row['reason'] for row in rows):
                report['kept'] = rows
            else:
                report = _prune(base, refresh, apply=apply, check=lambda: read_marker(marker_info), block_in_use=True,
                                edge_kits=tx.role == 'edge', before_edge_removal=before_edge_removal)
            if tx.role == 'edge':
                for row in rows:
                    if row.get('hold'):
                        _block(report, row['path'], row['reason'])
                report['kept'] = [row for row in report['kept'] if not row.get('hold')]
            return report
    except (Exception, KeyboardInterrupt) as error:
        return _block(report, base, 'Rollback retention held: ' + type(error).__name__ + ': ' + str(error))
    finally:
        seen = {i.get('path') for i in report['blocked'] if isinstance(i, dict)}
        report['blocked'].extend(i for i in incomplete if i['path'] not in seen)


def prune_pacman_cache(*, keep: int = PACCACHE_KEEP_VERSIONS, apply: bool = True, runner=None) -> dict:
    """Root-owned retention helper: run `paccache -rk2` (or `-dk2` for dry-run) (FB-14)."""
    keep_n = max(1, int(keep))
    flag = f'-rk{keep_n}' if apply else f'-dk{keep_n}'
    argv = ['/usr/bin/paccache', flag]
    if os.geteuid() != 0:
        return {'ok': False, 'applied': False, 'argv': argv, 'rc': 1, 'error': 'requires root'}
    if runner is None and not pathlib.Path('/usr/bin/paccache').is_file():
        return {'ok': False, 'applied': False, 'argv': argv, 'rc': 127, 'error': 'paccache not installed'}
    if runner is not None:
        rc, out, err = runner(argv)
    else:
        proc = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, timeout=300)
        rc, out, err = proc.returncode, proc.stdout, proc.stderr
    return {
        'ok': rc == 0,
        'applied': bool(apply and rc == 0),
        'argv': argv,
        'rc': rc,
        'stdout': (out.decode(errors='replace') if isinstance(out, bytes) else str(out))[:400],
        'stderr': (err.decode(errors='replace') if isinstance(err, bytes) else str(err))[:400],
    }


_SCRATCH_STAYS = ('Belongs to a live Claude session.', 'Its session is live again.', 'Directory contains a recently modified entry.', 'Unsaved work in ',
                  "Last used before Orca's last start", 'Orca stopped or started')


def scratch_round(report: dict, *, now: float, uid: int, proc=None, places=()) -> dict:
    """What a lead must know of one round: how many session folders went, how many stayed without a good reason, and
    the process that held them all. Watch reads it (`scratch_round_watch`)."""
    ours = f'/claude-{uid}/'
    reasons = {}
    for row in report['kept'] + report['blocked']:
        if ours in row['path']:
            why = 'Unsaved work' if row['reason'].startswith('Unsaved work in ') else re.sub(r'\d+', 'N', row['reason'])
            reasons[why] = reasons.get(why, 0) + 1
    held = next((row['reason'] for row in report['kept'] + report['blocked']       # one reason that stopped the round
                 if row['reason'].lower().endswith(('keeping claude session scratch dirs.', 'keeping /tmp entries.'))), '')
    facts = {'at': now, 'removed': sum(ours in row['path'] for row in report['removed']), 'left': 0, 'reason': held,
             'pid': None, 'ticks': None, 'started': None, 'folder': None, 'tab': None,
             'reasons': reasons}
    if held.startswith('Orca is not running'):
        return facts                    # Orca's own alert says it
    if not held:
        facts['left'] = sum(ours in row['path'] and not row['reason'].startswith(_SCRATCH_STAYS)
                            for row in report['kept'] + report['blocked'])
        return facts
    for place in places:
        root = pathlib.Path(place) / f'claude-{uid}'
        for folder in [*root.glob('s/*'), *root.glob('-*/*')]:
            try:
                facts['left'] += now - folder.lstat().st_mtime >= CLAUDE_SCRATCH_IDLE_S
            except OSError:
                continue
    named = re.match(r'(?:Live Claude (?:process|session|session record)|Cannot verify Claude process) (\d+) ', held)
    if named:
        facts['pid'] = int(named[1])
        process = (PROC if proc is None else pathlib.Path(proc)) / named[1]
        try:
            facts['folder'] = os.readlink(process / 'cwd')
            tab = re.search(rb'(?:^|\0)ORCA_TERMINAL_HANDLE=([A-Za-z0-9_-]{1,80})(?:\0|$)', (process / 'environ').read_bytes())
            facts['tab'] = tab[1].decode() if tab else None
            facts['ticks'] = int((process / 'stat').read_text().rsplit(')', 1)[1].split()[19])
            uptime = float((process.parent / 'uptime').read_text().split()[0])
            facts['started'] = now - uptime + facts['ticks'] / os.sysconf('SC_CLK_TCK')
        except (OSError, ValueError, IndexError):
            pass
    return facts


def root_tmp_hygiene(*, claude_base, apply: bool = True, **where) -> dict:
    """The hourly /tmp round: ended Claude sessions' scratch goes after an hour, except for seats that may come back."""
    return prune_tmp(owner_uid=_owner_uid(), apply=apply, claude_base=claude_base, claude_idle_s=CLAUDE_SCRATCH_IDLE_S,
                     orca_start=_orca_start, **where)


def root_hygiene(*, keep_pacman: int = PACCACHE_KEEP_VERSIONS, apply: bool = True, runner=None) -> dict:
    """Run the periodic package-cache cleanup. Release acceptance owns rollback retention."""
    return {'pacman': prune_pacman_cache(keep=keep_pacman, apply=apply, runner=runner)}


def hourly_root_round(*, apply: bool = True) -> None:
    """One `om-root-hygiene` round: print the report, then leave its result for Watch."""
    from om_core import CLAUDE_TMP_BASE, SCRATCH_ROUND, atomic
    root_rep = root_hygiene(apply=apply)
    tmp_rep = root_tmp_hygiene(claude_base=CLAUDE_TMP_BASE, apply=apply)
    print(json.dumps({
        **root_rep,
        'tmp': tmp_rep,
        'bytes_removed': tmp_rep['bytes_removed'],
        'areas': tmp_rep.get('areas', {}),
    }), flush=True)
    if apply:
        try:
            atomic(SCRATCH_ROUND, json.dumps(scratch_round(tmp_rep, now=time.time(), uid=_owner_uid(),
                                                           places=('/tmp', CLAUDE_TMP_BASE))))
        except OSError as error:            # the removals are done and printed; only Watch misses this round
            print(f'Round result not written ({type(error).__name__}).')


if __name__ == '__main__':
    import sys
    # Only installed code is imported by the privileged verifier subprocess or systemd timer.
    if pathlib.Path(__file__).resolve() != _INSTALLED_HELPER:
        raise SystemExit('Use the installed retention helper.')
    sys.path.insert(0, str(pathlib.Path(__file__).parent))
    args = sys.argv[1:]
    if '--user-hygiene' in args:
        apply = '--dry-run' not in args
        daily = daily_user_hygiene(apply=apply, include_tmp=False)
        weekly = maybe_weekly_cache_hygiene(apply=apply, force='--cache-hygiene' in args)
        print(json.dumps({
            'daily': daily,
            'weekly_caches': weekly,
            'bytes_removed': daily['bytes_removed'] + weekly['bytes_removed'],
            'areas': {**daily.get('areas', {}), **{f'cache_{k}': v for k, v in weekly.get('areas', {}).items()}},
        }))
    elif '--cache-hygiene' in args:
        print(json.dumps(maybe_weekly_cache_hygiene(apply='--dry-run' not in args, force=True)))
    elif '--root-hygiene' in args:
        apply = '--dry-run' not in args
        hourly_root_round(apply=apply)
        try:
            import om_task_cleanup
            om_task_cleanup.hourly_round(preview_only=not apply)
        except Exception as error:          # noqa: BLE001 - task cleanup errors stay isolated from disk hygiene
            print(f'Task cleanup round failed ({type(error).__name__}: {error}).', flush=True)
    elif len(args) == 4 and args[0] == '--remove-isolated':
        try:
            _remove_isolated(args[1], int(args[2]), int(args[3]))
        except Exception:
            raise SystemExit(_ISOLATED_HELD)
    else:
        print(json.dumps(prune_test_roots(int(args[0]))))
