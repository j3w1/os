#!/usr/bin/env python3
"""Write SHA256SUMS from the git-tracked files. A maintainer step for a reviewed release.

Never use it to "fix" a checksum mismatch in a downloaded release: that would bless
whatever bytes happen to be there. The file list comes from `git ls-files`, never
from walking the filesystem, so local-only files (editor state, anything covered
only by a global gitignore) cannot ride into a release, and every manifest path is
tracked by construction. `omctl host update apply` relies on that property when it
regenerates a stale manifest on a clean checkout.
"""
import hashlib
import os
import pathlib
import stat
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
MANIFEST = ROOT / 'SHA256SUMS'
ALLOWED_SYMLINK = ('CLAUDE.md', 'AGENTS.md')
ALLOWED_SYMLINK_DIGEST = hashlib.sha256(b'symlink\0' + ALLOWED_SYMLINK[1].encode()).hexdigest()


def hash_entry(root: pathlib.Path, rel: str) -> tuple[str | None, str | None]:
    parts = pathlib.PurePosixPath(rel).parts
    if not parts or parts[0] == '/' or '..' in parts or '.' in parts:
        return None, 'FAIL manifest: unsafe tracked path: ' + rel
    dir_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts[:-1]:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = nxt
        leaf = parts[-1]
        info = os.lstat(leaf, dir_fd=dir_fd)
        if stat.S_ISLNK(info.st_mode):
            if rel == ALLOWED_SYMLINK[0] and os.readlink(leaf, dir_fd=dir_fd) == ALLOWED_SYMLINK[1]:
                return ALLOWED_SYMLINK_DIGEST, None
            return None, 'FAIL manifest: a release must not contain symlinks: ' + rel
        if not stat.S_ISREG(info.st_mode):
            return None, 'FAIL manifest: a tracked file is missing from the working tree: ' + rel
        fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except FileNotFoundError:
        return None, 'FAIL manifest: a tracked file is missing from the working tree: ' + rel
    except OSError:
        return None, 'FAIL manifest: a release must not contain symlinks: ' + rel
    finally:
        os.close(dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None, 'FAIL manifest: a release must not contain symlinks: ' + rel
        with os.fdopen(fd, 'rb') as stream:
            fd = -1
            digest = hashlib.sha256(stream.read()).hexdigest()
    except OSError:
        return None, 'FAIL manifest: a release must not contain symlinks: ' + rel
    finally:
        if fd >= 0:
            os.close(fd)
    if rel == ALLOWED_SYMLINK[0] and digest == ALLOWED_SYMLINK_DIGEST:
        return None, 'FAIL manifest: regular ' + rel + ' collides with the reserved symlink digest.'
    return digest, None


def write_manifest(root: pathlib.Path, text: str) -> None:
    dir_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fd = os.open('SHA256SUMS', os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o644, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError('SHA256SUMS is not a regular file')
        os.ftruncate(fd, 0)
        with os.fdopen(fd, 'wb') as stream:
            fd = -1
            stream.write(text.encode('utf-8'))
    finally:
        if fd >= 0:
            os.close(fd)


def main() -> int:
    git = subprocess.run(['git', '-C', str(ROOT), 'ls-files', '-z'], capture_output=True, text=True)
    if git.returncode != 0:
        print('FAIL manifest: run this inside the git checkout: ' + (git.stderr.strip() or 'git unavailable'))
        return 1
    tracked = sorted(p for p in git.stdout.split('\0') if p and p != 'SHA256SUMS')
    if not tracked:
        print('FAIL manifest: git reported no tracked files; refusing to write an empty manifest.')
        return 1
    if MANIFEST.is_symlink():
        print('FAIL manifest: SHA256SUMS must be a regular file, not a symlink.')
        return 1
    lines = []
    for rel in tracked:
        digest, error = hash_entry(ROOT, rel)
        if error is not None:
            print(error)
            return 1
        lines.append(digest + '  ' + rel)
    try:
        write_manifest(ROOT, '\n'.join(lines) + '\n')
    except OSError:
        print('FAIL manifest: SHA256SUMS must be a regular file, not a symlink.')
        return 1
    print('PASS manifest: wrote ' + str(len(lines)) + ' hashes to SHA256SUMS.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
