#!/usr/bin/env python3
"""Write SHA256SUMS from the git-tracked files. A maintainer step for a reviewed release.

Never use it to "fix" a checksum mismatch in a downloaded release: that would bless
whatever bytes happen to be there. The file list comes from `git ls-files`, never
from walking the filesystem, so local-only files (editor state, anything covered
only by a global gitignore) cannot ride into a release, and every manifest path is
tracked by construction. `omctl host update apply` relies on that property when it
regenerates a stale manifest on a clean checkout.
"""
from contextlib import ExitStack
import hashlib
import os
import pathlib
import secrets
import stat
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
MANIFEST = ROOT / 'SHA256SUMS'
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
LINK_HASH = hashlib.sha256(b'symlink\0AGENTS.md').hexdigest()


def regular_bytes(root, name):
    """Resolve each component from an open parent and read only a regular file."""
    with ExitStack() as stack:
        parent = root
        for part in name.parts[:-1]:
            parent = os.open(part, DIR_FLAGS, dir_fd=parent)
            stack.callback(os.close, parent)
        fd = os.open(name.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        stack.callback(os.close, fd)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError('not a regular file: ' + str(name))
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            return stream.read()


def main() -> int:
    if MANIFEST.is_symlink() or (ROOT / '.git').is_symlink():
        print('FAIL manifest: SHA256SUMS and .git must not be symlinks.')
        return 1
    unmerged = subprocess.run(['git', '-C', str(ROOT), 'ls-files', '-u', '-z'], capture_output=True, text=True)
    if unmerged.returncode != 0:
        print('FAIL manifest: run this inside the git checkout: ' + (unmerged.stderr.strip() or 'git unavailable'))
        return 1
    if unmerged.stdout:
        paths = sorted({
            line.split('\t', 1)[1] for line in unmerged.stdout.split('\0')
            if '\t' in line and line.split('\t', 1)[1] != 'SHA256SUMS'
        })
        if paths:
            shown = ', '.join(paths[:10]) + (f' and {len(paths) - 10} more' if len(paths) > 10 else '')
            print('FAIL manifest: resolve unmerged files before regenerating SHA256SUMS: ' + shown + '.')
            return 1
    git = subprocess.run(['git', '-C', str(ROOT), 'ls-files', '-z'], capture_output=True, text=True)
    if git.returncode != 0:
        print('FAIL manifest: run this inside the git checkout: ' + (git.stderr.strip() or 'git unavailable'))
        return 1
    tracked = sorted(p for p in git.stdout.split('\0') if p and p != 'SHA256SUMS')
    if not tracked:
        print('FAIL manifest: git reported no tracked files; refusing to write an empty manifest.')
        return 1
    seen, duplicates = set(), []
    for rel in tracked:
        if rel in seen:
            duplicates.append(rel)
        else:
            seen.add(rel)
    if duplicates:
        unique = sorted(set(duplicates))
        shown = ', '.join(unique[:10]) + (f' and {len(unique) - 10} more' if len(unique) > 10 else '')
        print('FAIL manifest: duplicate tracked paths in index; refusing to write SHA256SUMS: ' + shown + '.')
        return 1
    lines = []
    root = None
    try:
        root = os.open(ROOT, DIR_FLAGS)
        for rel in tracked:
            if rel == 'CLAUDE.md' and stat.S_ISLNK(os.lstat(rel, dir_fd=root).st_mode):
                if os.readlink(rel, dir_fd=root) != 'AGENTS.md' or 'AGENTS.md' not in tracked:
                    print('FAIL manifest: unexpected symlink: ' + rel)
                    return 1
                digest = LINK_HASH
            else:
                digest = hashlib.sha256(regular_bytes(root, pathlib.PurePath(rel))).hexdigest()
                if rel == 'CLAUDE.md' and digest == LINK_HASH:
                    print('FAIL manifest: reserved symlink digest for regular CLAUDE.md.')
                    return 1
            lines.append(digest + '  ' + rel)
        # Replace the directory entry without truncating another hard link.
        tmp = '.SHA256SUMS.' + secrets.token_hex(16)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=root)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                stream.write('\n'.join(lines) + '\n')
            os.replace(tmp, MANIFEST.name, src_dir_fd=root, dst_dir_fd=root)
        except OSError:
            os.unlink(tmp, dir_fd=root)
            raise
    except OSError as exc:
        print('FAIL manifest: ' + str(exc))
        return 1
    finally:
        if root is not None:
            os.close(root)
    print('PASS manifest: wrote ' + str(len(lines)) + ' hashes to SHA256SUMS.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
