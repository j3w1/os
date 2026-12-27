#!/usr/bin/env python3
"""Check the release manifest: every listed file matches its hash, and nothing else ships.

Run before every install stage and by the release gate. A pass means the bytes are the ones the
manifest names; it does not make an untrusted release trustworthy. The second check
depends on what the release is:

  * a Git checkout, with Git available (dev): every tracked file must be listed;
  * an unpacked release archive (ce-edge, a bootstrap copy), which needs no Git: every
    file and symlink in the tree must be listed, apart from SHA256SUMS itself and the
    __pycache__ folders Python writes when the kit runs from it, which are never
    installed. Cut lists only regular files and checks the root rules link separately.
    ce-edge deliberately has no Git, so this mode must not depend on it.

A checkout whose Git cannot be run is a FAIL, not an archive: its .git folder would
otherwise be judged as unexpected release content, or its tracked set go unchecked.
"""
from contextlib import ExitStack
import hashlib
import os
import pathlib
import re
import stat
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
MANIFEST = ROOT / 'SHA256SUMS'
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
LINK_HASH = hashlib.sha256(b'symlink\0AGENTS.md').hexdigest()


def rules_link(root):
    try:
        return os.readlink('CLAUDE.md', dir_fd=root) == 'AGENTS.md'
    except OSError:
        return False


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
    try:
        with ExitStack() as stack:
            root = os.open(ROOT, DIR_FLAGS)
            stack.callback(os.close, root)
            return run(root)
    except OSError as exc:
        print('FAIL release manifest: ' + str(exc))
        return 1


def run(root) -> int:
    if MANIFEST.is_symlink() or (ROOT / '.git').is_symlink():
        print('FAIL release manifest: SHA256SUMS and .git must not be symlinks.')
        return 1
    linked = False
    listed, errors = set(), []
    try:
        lines = regular_bytes(root, pathlib.PurePath(MANIFEST.name)).decode('utf-8').splitlines()
    except FileNotFoundError:
        print('FAIL release manifest: SHA256SUMS is missing. Maintainers: python3 tools/make-manifest.py after the tests pass.')
        return 1
    except (OSError, UnicodeDecodeError) as e:
        print('FAIL release manifest: SHA256SUMS cannot be read (' + type(e).__name__ + ').')
        return 1
    for n, line in enumerate(lines, 1):
        digest, sep, rel = line.partition('  ')
        if not sep or not rel or len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest):
            errors.append('line ' + str(n) + ' of SHA256SUMS (malformed)')
            continue
        name = pathlib.PurePosixPath(rel)
        if (not name.parts or '\0' in rel or name.is_absolute() or '..' in name.parts
                or name.as_posix() != rel or rel in listed):
            errors.append(rel + ' (unsafe path)')
            continue
        listed.add(rel)
        try:
            if rel == 'CLAUDE.md' and digest == LINK_HASH:
                linked = ok = rules_link(root)
            else:
                ok = hashlib.sha256(regular_bytes(root, name)).hexdigest() == digest
        except OSError:
            ok = False
        if not ok:
            errors.append(rel)
    if linked and 'AGENTS.md' not in listed:
        errors.append('AGENTS.md (missing link target)')
    if errors:
        say('FAIL release manifest: these files do not match SHA256SUMS: ' + ', '.join(errors))
        return 1
    mode, detail = checkout_mode()
    if mode == 'broken':
        say('FAIL release manifest: ' + detail)
        return 1
    if mode == 'archive':
        # Cut omits the link from its regular-file manifest. Require the link
        # itself in that case, even if the directory walk would find nothing.
        if {'VERSION', 'RELEASE.json'} <= listed and 'CLAUDE.md' not in listed:
            if 'AGENTS.md' not in listed or not rules_link(root):
                say('FAIL release manifest: expected CLAUDE.md -> AGENTS.md in the release archive.')
                return 1
            listed.add('CLAUDE.md')
            linked = True
        extra = unlisted_files(root, listed, linked)
        if extra:
            say('FAIL release manifest: the unpacked release holds files SHA256SUMS does not list: '
                  + ', '.join(extra[:20]) + (' and ' + str(len(extra) - 20) + ' more' if len(extra) > 20 else '')
                  + '. Unpack a fresh copy into an empty folder.')
            return 1
        print('PASS release manifest: ' + str(len(listed)) + ' files match, and the unpacked release '
              'holds nothing else.')
        return 0
    tracked = {p for p in detail.split('\0') if p}
    # make-manifest writes the manifest from `git ls-files`, so every listed path is tracked. A
    # repository that tracks nothing, or not what the manifest lists, is not this release's
    # checkout (a stray `git init`, a borrowed .git): holding it to its own empty index would
    # pass anything.
    untracked = sorted(listed - tracked)
    if not tracked or untracked:
        say('FAIL release manifest: the Git repository at ' + str(ROOT) + ' does not track the files '
            'SHA256SUMS lists' + (': ' + ', '.join(untracked[:20]) if untracked else '') + '.')
        return 1
    unlisted = sorted(tracked - listed - {'SHA256SUMS'})
    if unlisted:
        say('FAIL release manifest: tracked files missing from SHA256SUMS: ' + ', '.join(unlisted)
              + '. Maintainers: python3 tools/make-manifest.py.')
        return 1
    print('PASS release manifest: ' + str(len(listed)) + ' files match, and every tracked file is listed.')
    return 0


def say(text):
    """Print a verdict even when a file name is not valid in the locale's encoding."""
    sys.stdout.write(text.encode(sys.stdout.encoding or 'utf-8', 'backslashreplace')
                     .decode(sys.stdout.encoding or 'utf-8') + '\n')


def git(*args):
    """(exit code, stdout) of git in ROOT, or None when no git executable can be run.

    GIT_* variables are dropped, so GIT_DIR or GIT_WORK_TREE cannot point the check at
    another repository."""
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    try:
        r = subprocess.run(['git', '-C', str(ROOT), *args], capture_output=True, text=True, env=env)
    except OSError:
        return None
    return r.returncode, r.stdout


def checkout_mode():
    """('git', tracked files NUL-separated), ('archive', ''), or ('broken', why).

    A Git checkout is one whose own top level is ROOT: an archive unpacked somewhere inside
    another repository is still an archive."""
    marker = ROOT / '.git'
    top = git('rev-parse', '--show-toplevel')
    if top is None or top[0] != 0:
        if marker.exists() or marker.is_symlink():
            return 'broken', ('this is a Git checkout (' + str(marker) + '), but '
                              + ('no git executable is installed' if top is None else 'git cannot read it')
                              + '; the tracked-file check cannot run. Verify an unpacked release instead.')
        return 'archive', ''
    if pathlib.Path(top[1].strip()).resolve() != ROOT:
        return 'archive', ''
    listed = git('ls-files', '-z')
    if listed is None or listed[0] != 0:
        return 'broken', 'git ls-files failed in ' + str(ROOT) + '.'
    return 'git', listed[1]


PYC = re.compile(r'(?P<stem>[^.]+)\.[A-Za-z0-9_-]+(?:\.opt-[12])?\.pyc\Z')


def unlisted_files(root, listed, linked):
    """Inspect each folder through its open descriptor, including bytecode caches."""
    extra, seen = [], set()

    def walk(folder, prefix, cache=False):
        for name in os.listdir(folder):
            rel = prefix + name
            try:
                info = os.stat(name, dir_fd=folder, follow_symlinks=False)
                if cache:
                    # Only bytecode for a listed source beside this cache may be ignored.
                    match = PYC.fullmatch(name)
                    source = prefix.removesuffix('__pycache__/') + match['stem'] + '.py' if match else None
                    if not stat.S_ISREG(info.st_mode) or source not in listed:
                        extra.append(rel)
                elif stat.S_ISDIR(info.st_mode):
                    child = os.open(name, DIR_FLAGS, dir_fd=folder)
                    try:
                        walk(child, rel + '/', name == '__pycache__')
                        if not os.path.samestat(os.fstat(child), os.lstat(name, dir_fd=folder)):
                            extra.append(rel)
                    finally:
                        os.close(child)
                elif linked and rel == 'CLAUDE.md':
                    if rules_link(root):
                        seen.add(rel)
                elif stat.S_ISREG(info.st_mode) and (rel == 'SHA256SUMS' or rel in listed):
                    seen.add(rel)
                else:
                    extra.append(rel)
            except OSError:
                extra.append(rel + ' (unreadable)')

    walk(root, '')
    return sorted(set(extra) | ((listed | {'SHA256SUMS'}) - seen))


if __name__ == '__main__':
    sys.exit(main())
