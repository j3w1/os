"""A root-owned copy of one exact commit, verified object by object (#62 F-1).

The canonical checkouts live in the coding workers' write set: a worker can change their files,
their refs, their .git/config (hooks, fsmonitor, filters, lazy-fetch promisors) and their replace
objects. So nothing root installs or executes may come from a checkout's working tree, and no git
command whose configuration a worker controls may run with root's authority.

This module builds the alternative. Given a commit id that came from somewhere workers cannot
write (the owner's approval, or GitHub's own answer for main), it:

1. asks an unprivileged, network-less reader for raw objects (`git cat-file --batch` inside a
   confined unit: whatever the repository's configuration makes git do there, it does without
   privileges, without a network and without the owner's credentials);
2. verifies every object root receives by hashing it (`<type> <size>\\0<content>` must hash to
   the id that was asked for), walking from the commit to its tree, every subtree and every blob,
   so a lying reader can withhold an object but never substitute one;
3. writes the files into a fresh root-owned directory with their recorded modes, refusing
   symlinks (except the root CLAUDE.md -> AGENTS.md link), submodules and paths that could escape.

The result is exactly the reviewed commit's tracked files, or nothing.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import os
import pathlib
import re
import shutil
import subprocess
import tarfile
import uuid
import zlib

SHA1 = re.compile(r'[0-9a-f]{40}\Z')
SHA256 = re.compile(r'[0-9a-f]{64}\Z')
MAX_OBJECT = 64 * 1024 * 1024
MAX_FILES = 20000
MAX_ARCHIVE = 128 * 1024 * 1024
SAFE_NAME = re.compile(r'[A-Za-z0-9._@+-][A-Za-z0-9._@+ -]{0,254}\Z')
ALLOWED_SYMLINK = ('CLAUDE.md', 'AGENTS.md')


class Unverified(Exception):
    pass


def object_id(kind: str, data: bytes, *, algorithm: str = 'sha1') -> str:
    return hashlib.new(algorithm, kind.encode() + b' ' + str(len(data)).encode() + b'\0' + data).hexdigest()


def parse_batch(raw: bytes, wanted: list[str]) -> dict[str, tuple[str, bytes]]:
    """`git cat-file --batch` output for `wanted`, each object re-hashed; anything else refused."""
    out, pos = {}, 0
    for oid in wanted:
        end = raw.find(b'\n', pos)
        if end < 0:
            raise Unverified('truncated reader output')
        header = raw[pos:end].decode('ascii', 'replace').split(' ')
        pos = end + 1
        if len(header) == 2 and header[1] == 'missing':
            raise Unverified('object ' + oid + ' is missing from the repository')
        if len(header) != 3 or header[0] != oid or header[1] not in ('commit', 'tree', 'blob'):
            raise Unverified('unexpected reader header for ' + oid)
        size = int(header[2])
        if size > MAX_OBJECT:
            raise Unverified('object ' + oid + ' is too large')
        data = raw[pos:pos + size]
        if len(data) != size or raw[pos + size:pos + size + 1] != b'\n':
            raise Unverified('truncated object ' + oid)
        pos += size + 1
        if object_id(header[1], data) != oid:
            raise Unverified('object ' + oid + ' does not hash to its id')
        out[oid] = (header[1], data)
    if pos != len(raw):
        raise Unverified('the reader returned more than was asked for')
    return out


def commit_tree(data: bytes) -> str:
    first = data.split(b'\n', 1)[0].decode('ascii', 'replace')
    if not first.startswith('tree ') or not SHA1.fullmatch(first[5:]):
        raise Unverified('the commit names no tree')
    return first[5:]


def commit_parents(data: bytes) -> list[str]:
    """Read parent ids from a commit's headers, refusing malformed or ambiguous headers."""
    headers, separator, _ = data.partition(b'\n\n')
    if not separator or b'\0' in data:
        raise Unverified('malformed commit')
    commit_tree(data)
    parents, identities = [], set()
    previous, parents_closed = b'tree', False
    for line in headers.split(b'\n')[1:]:
        if line.startswith(b' '):
            if previous in (b'tree', b'parent', b'author', b'committer'):
                raise Unverified('malformed commit header continuation')
            continue
        key, space, value = line.partition(b' ')
        if not space or not value or not re.fullmatch(rb'[A-Za-z0-9-]+', key):
            raise Unverified('malformed commit header')
        if key == b'tree':
            raise Unverified('the commit names more than one tree')
        if key == b'parent':
            if parents_closed or not re.fullmatch(rb'[0-9a-f]{40}', value):
                raise Unverified('malformed commit parent')
            parents.append(value.decode('ascii'))
        else:
            parents_closed = True
            if key in (b'author', b'committer'):
                if key in identities:
                    raise Unverified('duplicate commit identity')
                identities.add(key)
        previous = key
    if identities != {b'author', b'committer'}:
        raise Unverified('the commit has no author or committer')
    return parents


def is_ancestor(repo, ancestor, descendant, *, limit, run=None, as_root=None) -> bool | None:
    """True/False from hash-verified commit parents, or None when bounded proof is unavailable.

    Read one breadth-first batch per level, at most `limit` distinct commits in total. Even an exact match must
    be a verified, well-formed commit. Git refs, replace objects, grafts and shallow history supply no parentage.
    """
    if (type(limit) is not int or limit < 1 or any(not isinstance(oid, str) or not SHA1.fullmatch(oid)
                                                for oid in (ancestor, descendant))):
        return None
    seen, level = set(), [descendant]
    try:
        while level:
            if len(seen) + len(level) > limit:
                return None
            objects = fetch(repo, level, run=run, as_root=as_root)
            seen.update(level)
            next_level = set()
            for oid in level:
                kind, data = objects[oid]
                if kind != 'commit':
                    return None
                next_level.update(parent for parent in commit_parents(data) if parent not in seen)
            if ancestor in level:
                return True
            level = sorted(next_level)
    except Exception:
        # An unreadable object or failed confined reader is unknown, never a negative proof or an acceptance.
        return None
    return False


def tree_entries(data: bytes) -> list[tuple[str, str, str]]:
    """(mode, name, id) entries of a raw tree object."""
    entries, pos = [], 0
    while pos < len(data):
        space = data.find(b' ', pos)
        nul = data.find(b'\0', space)
        if space < 0 or nul < 0 or nul + 21 > len(data):
            raise Unverified('malformed tree')
        mode = data[pos:space].decode('ascii')
        name = data[space + 1:nul].decode('utf-8')
        oid = data[nul + 1:nul + 21].hex()
        entries.append((mode, name, oid))
        pos = nul + 21
    return entries


def reader_argv(repo: pathlib.Path, *, as_root: bool, unit=None) -> list[str]:
    """The confined reader: the owner's uid without privileges, no network, nothing writable."""
    env = ['GIT_CONFIG_NOSYSTEM=1', 'GIT_CONFIG_GLOBAL=/dev/null', 'GIT_NO_REPLACE_OBJECTS=1', 'GIT_NO_LAZY_FETCH=1',
           'GIT_TERMINAL_PROMPT=0', 'GIT_OPTIONAL_LOCKS=0', 'HOME=/nonexistent', 'PATH=/usr/bin', 'LC_ALL=C']
    git = ['/usr/bin/git', '-c', 'safe.directory=*', '-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=/dev/null',
           '-c', 'protocol.allow=never', '-C', str(repo), 'cat-file', '--batch']
    if not as_root:
        return ['/usr/bin/env', '-i', *env, *git]
    import ce_core as c
    from ce_policy import owner_terminal_props
    unit = unit or 'ce-owner-reader-' + uuid.uuid4().hex[:12] + '.service'
    props = ['NoNewPrivileges=yes', 'PrivateNetwork=yes', 'ProtectSystem=strict', 'ProtectHome=read-only', 'PrivateTmp=yes',
             'PrivateDevices=yes', 'PrivatePIDs=yes', 'CapabilityBoundingSet=', 'RestrictSUIDSGID=yes', 'LockPersonality=yes',
             'InaccessiblePaths=-/run/dbus -/run/user -/root -' + str(c.HOME / '.ssh'), 'RuntimeMaxSec=300', 'MemoryMax=1G']
    props += owner_terminal_props(unit)
    return (['systemd-run', '--quiet', '--collect', '--wait', '--pipe', '--service-type=exec', '--expand-environment=no',
             '--uid=' + c.OWNER, '--gid=' + c.OWNER, '--unit=' + unit] + ['--property=' + p for p in props]
            + ['--setenv=' + e for e in env] + ['--', *git])


def fetch(repo, ids, run=None, as_root=None) -> dict:
    as_root = os.geteuid() == 0 if as_root is None else as_root
    run = run or (lambda argv, data: subprocess.run(argv, input=data, capture_output=True, timeout=600))
    p = run(reader_argv(pathlib.Path(repo), as_root=as_root), ''.join(i + '\n' for i in ids).encode())
    if getattr(p, 'returncode', 1) != 0:
        raise Unverified('the object reader failed (exit ' + str(getattr(p, 'returncode', '?')) + ')')
    return parse_batch(p.stdout, list(ids))


def _check_name(name: str, *, context: str = 'the commit') -> None:
    if not SAFE_NAME.fullmatch(name) or name in ('.', '..', '.git') or '/' in name or '\0' in name:
        raise Unverified('unsafe path name in ' + context + ': ' + repr(name)[:80])


def _write_regular(path: pathlib.Path, content: bytes, mode: int) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, 'wb') as f:
        f.write(content)
    os.chmod(path, mode)


def materialize(repo, commit: str, dest: pathlib.Path, *, run=None, as_root=None) -> dict:
    """Write commit's tracked files into dest (which must not exist). Returns its identity."""
    if not SHA1.fullmatch(commit or ''):
        raise Unverified('a full 40-hex commit id is required')
    dest = pathlib.Path(dest)
    if dest.exists() or dest.is_symlink():
        raise Unverified(str(dest) + ' already exists')
    objects = fetch(repo, [commit], run, as_root)
    kind, data = objects[commit]
    if kind != 'commit':
        raise Unverified(commit + ' is not a commit')
    tree = commit_tree(data)
    os.mkdir(dest, 0o700)
    try:
        files = 0
        level = [(tree, dest, '')]
        while level:
            got = fetch(repo, [t for t, _, _ in level], run, as_root)
            blobs, links, next_level = [], [], []
            for tid, folder, rel in level:
                kind, data = got[tid]
                if kind != 'tree':
                    raise Unverified(rel + ' is not a tree')
                for mode, name, oid in tree_entries(data):
                    _check_name(name)
                    path, sub = folder / name, (rel + '/' + name).lstrip('/')
                    if mode == '40000':
                        os.mkdir(path, 0o755)
                        next_level.append((oid, path, sub))
                    elif mode in ('100644', '100755'):
                        blobs.append((oid, path, 0o755 if mode == '100755' else 0o644, sub))
                    elif mode == '120000' and not rel and name == ALLOWED_SYMLINK[0]:
                        links.append((oid, path, sub))
                    else:
                        raise Unverified(sub + ': mode ' + mode + ' (symlinks and submodules are refused)')
            files += len(blobs) + len(links)
            if files > MAX_FILES:
                raise Unverified('the commit holds too many files')
            if blobs or links:
                got_blobs = fetch(repo, sorted({b[0] for b in blobs} | {l[0] for l in links}), run, as_root)
                for oid, path, mode, sub in blobs:
                    kind, content = got_blobs[oid]
                    if kind != 'blob':
                        raise Unverified(sub + ' is not a blob')
                    _write_regular(path, content, mode)
                for oid, path, sub in links:
                    kind, content = got_blobs[oid]
                    if kind != 'blob':
                        raise Unverified(sub + ' is not a blob')
                    if content != ALLOWED_SYMLINK[1].encode('ascii'):
                        raise Unverified(sub + ': symlink target is refused')
                    os.symlink(ALLOWED_SYMLINK[1], path)
            level = next_level
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    return {'commit': commit, 'tree': tree, 'files': files, 'path': str(dest)}


def unpack_archive(archive: pathlib.Path | io.BytesIO, dest: pathlib.Path, prefix: str) -> None:
    """Validate the complete Cut archive before creating any files. Never use extractall."""
    try:
        with gzip.open(archive, 'rb') as stream:
            data = stream.read(MAX_ARCHIVE + 1)
        if len(data) > MAX_ARCHIVE:
            raise Unverified('expanded archive exceeds the size limit')
        with tarfile.open(fileobj=io.BytesIO(data), mode='r:') as tar:
            members = {}
            for entry in tar:
                if len(members) >= MAX_FILES:
                    raise Unverified('too many archive entries')
                parts = entry.name.split('/')
                if len(parts) > 64 or parts[0] != prefix:
                    raise Unverified('unexpected release archive path')
                for name in parts:
                    _check_name(name, context='the archive')
                rel = '/'.join(parts[1:])
                if rel in members:
                    raise Unverified('duplicate archive entry: ' + entry.name)
                parent = members.get(rel.rpartition('/')[0])
                if rel and (parent is None or not parent.isdir()):
                    raise Unverified('archive parent is missing or not a directory: ' + rel)
                if not rel and not entry.isdir():
                    raise Unverified('archive root is not a directory')
                if entry.size < 0 or entry.size > MAX_OBJECT or entry.sparse is not None:
                    raise Unverified('invalid archive member size or sparse file: ' + rel)
                if entry.type not in (tarfile.REGTYPE, tarfile.AREGTYPE):
                    if entry.size or not (entry.isdir() or (entry.issym() and (rel, entry.linkname) == ALLOWED_SYMLINK)):
                        raise Unverified('refused archive member type: ' + rel)
                members[rel] = entry
            if not members:
                raise Unverified('empty archive')
            # Cut writes directories before children. Every parent was checked above.
            dest.mkdir(mode=0o700)
            for rel, entry in members.items():
                path = dest / rel
                if not rel:
                    continue
                if entry.isdir():
                    path.mkdir()
                    path.chmod(0o755)
                elif entry.issym():
                    os.symlink(ALLOWED_SYMLINK[1], path)
                else:
                    with tar.extractfile(entry) as stream:
                        content = stream.read()
                    if len(content) != entry.size:
                        raise Unverified('short archive member: ' + rel)
                    _write_regular(path, content, 0o755 if entry.mode & 0o111 else 0o644)
    except (EOFError, OSError, tarfile.TarError, zlib.error) as exc:
        raise Unverified('cannot unpack release archive: ' + str(exc)[:160]) from None


def verify_manifest_tree(root: pathlib.Path) -> tuple[int, str]:
    """Compare the complete tree with Cut's manifest, without executing archive code."""
    sums = root / 'SHA256SUMS'
    if sums.is_symlink() or not sums.is_file():
        raise Unverified('missing regular SHA256SUMS')
    raw = sums.read_bytes()
    listed = {}
    for line in raw.decode('utf-8').splitlines():
        digest, _, rel = line.partition('  ')
        if not SHA256.fullmatch(digest) or not rel or rel in listed:
            raise Unverified('invalid or duplicate SHA256SUMS entry')
        listed[rel] = digest
    if not {'VERSION', 'RELEASE.json'} <= listed.keys():
        raise Unverified('missing version or release identity in SHA256SUMS')

    def unreadable(exc):
        raise Unverified('cannot inspect release folder') from exc

    # Walk actual paths, never file names supplied by the manifest.
    found = set()
    for folder, dirs, files in os.walk(root, onerror=unreadable):
        for name in dirs + files:
            path = pathlib.Path(folder) / name
            rel = path.relative_to(root).as_posix()
            _check_name(name, context='the release')
            if path.is_symlink():
                if (rel, os.readlink(path)) != ALLOWED_SYMLINK:
                    raise Unverified('unexpected symlink: ' + rel)
            elif not path.is_dir() and path != sums:
                if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != listed.get(rel):
                    raise Unverified('manifest checksum mismatch: ' + rel)
                found.add(rel)
    if found != listed.keys():
        raise Unverified('missing files named by SHA256SUMS')
    return len(found), hashlib.sha256(raw).hexdigest()
