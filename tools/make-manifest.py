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
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
MANIFEST = ROOT / 'SHA256SUMS'
LINK_HASH = hashlib.sha256(b'symlink\0AGENTS.md').hexdigest()


def main() -> int:
    if MANIFEST.is_symlink() or (ROOT / '.git').is_symlink():
        print('FAIL manifest: SHA256SUMS and .git must not be symlinks.')
        return 1
    git = subprocess.run(['git', '-C', str(ROOT), 'ls-files', '-z'], capture_output=True, text=True)
    if git.returncode != 0:
        print('FAIL manifest: run this inside the git checkout: ' + (git.stderr.strip() or 'git unavailable'))
        return 1
    tracked = sorted(p for p in git.stdout.split('\0') if p and p != 'SHA256SUMS')
    if not tracked:
        print('FAIL manifest: git reported no tracked files; refusing to write an empty manifest.')
        return 1
    lines = []
    try:
        for rel in tracked:
            path = ROOT / rel
            if any((ROOT / p).is_symlink() for p in reversed(pathlib.PurePath(rel).parents)):
                print('FAIL manifest: symlink in tracked path: ' + rel)
                return 1
            if path.is_symlink():
                if rel != 'CLAUDE.md' or os.readlink(path) != 'AGENTS.md' or 'AGENTS.md' not in tracked:
                    print('FAIL manifest: unexpected symlink: ' + rel)
                    return 1
                digest = LINK_HASH
            elif path.is_file():
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                if rel == 'CLAUDE.md' and digest == LINK_HASH:
                    print('FAIL manifest: reserved symlink digest for regular CLAUDE.md.')
                    return 1
            else:
                print('FAIL manifest: a tracked file is missing from the working tree: ' + rel)
                return 1
            lines.append(digest + '  ' + rel)
        # Replace the directory entry without truncating another hard link.
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            tmp = pathlib.Path(folder) / 'SHA256SUMS'
            tmp.write_text('\n'.join(lines) + '\n')
            tmp.replace(MANIFEST)
    except OSError as exc:
        print('FAIL manifest: ' + str(exc))
        return 1
    print('PASS manifest: wrote ' + str(len(lines)) + ' hashes to SHA256SUMS.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
