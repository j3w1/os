#!/usr/bin/env python3
"""Check the release manifest: every listed file matches its hash, and nothing else ships.

Run before every install stage and by the release gate. A pass means the bytes are the ones the
manifest names; it does not make an untrusted release trustworthy. The second check
depends on what the release is:

  * a Git checkout, with Git available (dev): every tracked file must be listed;
  * an unpacked release archive (ce-edge, a bootstrap copy), which needs no Git: every
    file and symlink in the tree must be listed, apart from SHA256SUMS itself and the
    __pycache__ folders Python writes when the kit runs from it, which are never
    installed. ce-edge deliberately has no Git, so this mode must not depend on it.

A checkout whose Git cannot be run is a FAIL, not an archive: its .git folder would
otherwise be judged as unexpected release content, or its tracked set go unchecked.
"""
import hashlib
import os
import pathlib
import re
import stat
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
        return path.is_symlink() and os.readlink(path) == ALLOWED_SYMLINK[1]
    except OSError:
        return False


def read_manifest_text(root: pathlib.Path) -> str:
    dir_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fd = os.open('SHA256SUMS', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError('SHA256SUMS is not a regular file')
        with os.fdopen(fd, 'rb') as stream:
            fd = -1
            return stream.read().decode('utf-8')
    finally:
        if fd >= 0:
            os.close(fd)


def verify_entry(root: pathlib.Path, rel: str, digest: str) -> bool:
    parts = pathlib.PurePosixPath(rel).parts
    dir_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts[:-1]:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = nxt
        leaf = parts[-1]
        info = os.lstat(leaf, dir_fd=dir_fd)
        if stat.S_ISLNK(info.st_mode):
            return (rel == ALLOWED_SYMLINK[0]
                    and os.readlink(leaf, dir_fd=dir_fd) == ALLOWED_SYMLINK[1]
                    and digest == ALLOWED_SYMLINK_DIGEST)
        if not stat.S_ISREG(info.st_mode):
            return False
        if rel == ALLOWED_SYMLINK[0] and digest == ALLOWED_SYMLINK_DIGEST:
            return False
        fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return False
        with os.fdopen(fd, 'rb') as stream:
            fd = -1
            return hashlib.sha256(stream.read()).hexdigest() == digest
    finally:
        if fd >= 0:
            os.close(fd)


def main() -> int:
    if MANIFEST.is_symlink():
        print('FAIL release manifest: SHA256SUMS must be a regular file, not a symlink.')
        return 1
    listed, errors = set(), []
    try:
        lines = read_manifest_text(ROOT).splitlines()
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
        if name.is_absolute() or '..' in name.parts or '.' in name.parts or rel != name.as_posix():
            errors.append(rel + ' (unsafe path)')
            continue
        if rel in listed:
            errors.append(rel + ' (duplicate)')
            continue
        listed.add(rel)
        try:
            ok = verify_entry(ROOT, rel, digest)
        except OSError:
            ok = False
        if not ok:
            errors.append(rel)
    if errors:
        say('FAIL release manifest: these files do not match SHA256SUMS: ' + ', '.join(errors))
        return 1
    mode, detail = checkout_mode()
    if mode == 'broken':
        say('FAIL release manifest: ' + detail)
        return 1
    if mode == 'archive':
        extra = unlisted_files(listed)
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


def bytecode_cache(folder, listed):
    """Whether `folder` is only the bytecode Python wrote for listed sources beside it.

    Running the kit from this tree writes __pycache__ before the tree is verified again, and
    such caches are never installed. But Python prefers a cached .pyc to the source it checks,
    so nothing else may hide in one: a real folder, no subfolders, and only regular files
    named STEM.TAG[.opt-N].pyc for a listed STEM.py next to it."""
    if folder.is_symlink() or not folder.is_dir():
        return False
    parent = folder.parent.relative_to(ROOT).as_posix()
    try:
        entries = list(os.scandir(folder))
    except OSError:
        return False
    for entry in entries:
        m = PYC.match(entry.name)
        if not m or not entry.is_file(follow_symlinks=False):
            return False
        source = (parent + '/' if parent != '.' else '') + m['stem'] + '.py'
        if source not in listed:
            return False
    return True


def unlisted_files(listed):
    """Every file or symlink under ROOT that the manifest does not list, as sorted paths.

    Uses os.scandir with follow_symlinks=False so no symlink is ever dereferenced.
    A folder that cannot be read counts as unlisted: what it holds would otherwise go unseen."""
    extra = []
    stack = [ROOT]
    while stack:
        here = stack.pop()
        try:
            with os.scandir(here) as it:
                entries = list(it)
        except OSError:
            extra.append(here.relative_to(ROOT).as_posix() + ' (unreadable)')
            continue
        for entry in entries:
            path = pathlib.Path(entry.path)
            rel = path.relative_to(ROOT).as_posix()
            try:
                is_link = entry.is_symlink()
                is_dir = not is_link and entry.is_dir(follow_symlinks=False)
            except OSError:
                extra.append(rel + ' (unreadable)')
                continue
            if is_dir:
                if entry.name == '__pycache__' and bytecode_cache(path, listed):
                    continue
                stack.append(path)
                continue
            if rel == 'SHA256SUMS' and not is_link:
                continue
            if rel not in listed or (is_link and not allowed_symlink(rel, path)):
                extra.append(rel)
    return sorted(extra)

if __name__ == '__main__':
    sys.exit(main())
