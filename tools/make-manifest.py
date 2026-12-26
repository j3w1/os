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
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
MANIFEST = ROOT / 'SHA256SUMS'
ALLOWED_SYMLINK = ('CLAUDE.md', 'AGENTS.md')
ALLOWED_SYMLINK_DIGEST = hashlib.sha256(b'symlink\0' + ALLOWED_SYMLINK[1].encode()).hexdigest()


def allowed_symlink(rel: str, path: pathlib.Path) -> bool:
    if rel != ALLOWED_SYMLINK[0]:
        return False
    try:
        return os.readlink(path) == ALLOWED_SYMLINK[1]
    except OSError:
        return False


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
        print('FAIL manifest: SHA256SUMS must not be a symlink.')
        return 1
    lines = []
    for rel in tracked:
        path = ROOT / rel
        if path.is_symlink():
            if not allowed_symlink(rel, path):
                print('FAIL manifest: a release must not contain symlinks: ' + rel)
                return 1
            lines.append(ALLOWED_SYMLINK_DIGEST + '  ' + rel)
            continue
        if not path.is_file():
            print('FAIL manifest: a tracked file is missing from the working tree: ' + rel)
            return 1
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if rel == ALLOWED_SYMLINK[0] and digest == ALLOWED_SYMLINK_DIGEST:
            print('FAIL manifest: regular ' + rel + ' collides with the reserved symlink digest.')
            return 1
        lines.append(digest + '  ' + rel)
    MANIFEST.unlink(missing_ok=True)
    MANIFEST.write_text('\n'.join(lines) + '\n')
    print('PASS manifest: wrote ' + str(len(lines)) + ' hashes to SHA256SUMS.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
