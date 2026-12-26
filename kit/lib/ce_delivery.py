"""One of the owner's files to the owner's Telegram DM (owner.file.send), without Hermes touching it.

Hermes cannot see the owner's home (ProtectHome=tmpfs), and an unreadable MEDIA: path is dropped by
the gateway without a word. So CE delivers: the file is read as the owner, in the owner's confined
context (`read` below, run through as_owner), only under the folders meant for sharing; root copies the
bytes into a sealed memory file, and the Telegram relay, which alone holds the bot token, checks size
and digest and sends it. Nothing is staged on disk and nothing needs cleaning.

What a file must be: a regular file under ~/archive, ~/evidence, ~/dev, ~/worktrees or the task
scratch folders, reached without any symbolic link, with one hard link (a credential linked into a
shared folder has two), at most 50 MB, unchanged while it was read, not named like a key or an
environment file, and, when it is text, free of credential-shaped values.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import pathlib
import re
import stat
import sys

MAX_BYTES = 50_000_000              # Telegram's documented sendDocument limit
ROOTS = ('archive', 'evidence', 'dev', 'worktrees', '.cache/ce-dev/tasks')
DENIED_NAMES = ('.env', '.env.*', '*.env', '*.pem', '*.key', '*.p12', '*.pfx', 'id_rsa*', 'id_ed25519*', 'id_ecdsa*',
                '*.kdbx', '.netrc', '.npmrc', '.pypirc', 'auth.json', '*credentials*', '*.age', 'known_hosts')
NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._ +-]{0,127}\Z')


class Refused(ValueError):
    pass


def resolve(text: str, home: pathlib.Path) -> tuple[pathlib.Path, str]:
    """The requested path as a path under one allowed root, lexically (no link is followed here):
    (absolute path, the root it is under). '~/' means the owner's home."""
    if not isinstance(text, str) or not text.strip() or '\x00' in text:
        raise Refused('Name the file by its path.')
    raw = text.strip()
    path = home / raw[2:] if raw.startswith('~/') else pathlib.Path(raw)
    if not path.is_absolute() or any(part in ('..', '.') for part in pathlib.PurePosixPath(raw).parts):
        raise Refused('Give an absolute path or one starting with ~/, without . or .. parts.')
    for root in ROOTS:
        base = home / root
        try:
            rel = path.relative_to(base)
        except ValueError:
            continue
        if not rel.parts:
            raise Refused('That is a folder, not a file.')
        return path, root
    raise Refused('OS sends files from ~/archive, ~/evidence, ~/dev, ~/worktrees or the task scratch folders only.')


def denied_name(path: pathlib.Path) -> bool:
    return any(fnmatch.fnmatch(path.name.lower(), pattern) for pattern in DENIED_NAMES) \
        or any(part in ('.ssh', '.gnupg', '.git') for part in path.parts)


def open_nofollow(path: pathlib.Path) -> int:
    """Walk from / one component at a time with O_NOFOLLOW: a symbolic link anywhere on the way refuses."""
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        parts = path.parts[1:]
        for i, part in enumerate(parts):
            last = i == len(parts) - 1
            # O_NONBLOCK: a FIFO or device at the end opens without waiting and is refused by fstat.
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | (os.O_NONBLOCK if last else os.O_DIRECTORY)
            try:
                nxt = os.open(part, flags, dir_fd=fd)
            except OSError as e:
                try:
                    link = stat.S_ISLNK(os.stat(part, dir_fd=fd, follow_symlinks=False).st_mode)
                except OSError:
                    link = False
                if link:      # a link to a folder fails O_DIRECTORY|O_NOFOLLOW as "not a folder"
                    raise Refused('A symbolic link is on the way to that file; OS does not follow links.') from None
                raise Refused({40: 'A symbolic link is on the way to that file; OS does not follow links.',
                               2: 'There is no such file.', 13: 'The owner cannot read that file.',
                               20: 'A part of that path is not a folder.'}.get(e.errno, 'That file cannot be opened ('
                                                                                     + os.strerror(e.errno) + ').')) from None
            os.close(fd)
            fd = nxt
        return fd
    except BaseException:
        os.close(fd)
        raise


def read(text: str, home: pathlib.Path, limit=MAX_BYTES) -> tuple[bytes, dict]:
    """The file's bytes and identity, read as whoever runs this (the owner, confined). Raises Refused."""
    path, root = resolve(text, home)
    if denied_name(path):
        raise Refused('That file is named like a key, a credential or an environment file; OS does not send it.')
    fd = open_nofollow(path)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise Refused('That is not a regular file.')
        if before.st_nlink != 1:
            raise Refused('That file has another hard link; OS sends only a file with one name.')
        if before.st_size == 0:
            raise Refused('That file is empty.')
        if before.st_size > limit:
            raise Refused('That file is ' + size_text(before.st_size) + '; Telegram takes at most ' + size_text(limit)
                          + '. Send a smaller part, or compress it first.')
        chunks, total = [], 0
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise Refused('That file grew past ' + size_text(limit) + ' while it was read.')
            chunks.append(chunk)
        after = os.fstat(fd)
    finally:
        os.close(fd)
    data = b''.join(chunks)
    if (after.st_size, after.st_mtime_ns, after.st_ino) != (before.st_size, before.st_mtime_ns, before.st_ino) \
            or len(data) != before.st_size:
        raise Refused('That file changed while it was read; ask again once it is finished.')
    return data, {'name': path.name, 'root': root, 'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}


def size_text(n: int) -> str:
    return (str(round(n / 1_000_000, 1)).rstrip('0').rstrip('.') + ' MB') if n >= 1_000_000 else \
        (str(n // 1000) + ' KB' if n >= 1000 else str(n) + ' bytes')


def _text(data: bytes) -> str:
    """The file as text for the scan, whatever its encoding: UTF-16 with a byte-order mark, else UTF-8 with
    anything undecodable replaced (a Latin-1 or binary file is still scanned for what reads as text)."""
    if data[:2] in (b'\xff\xfe', b'\xfe\xff'):
        return data.decode('utf-16', errors='replace')
    return data.decode('utf-8', errors='replace')


def secret_findings(data: bytes) -> list[str]:
    """Credential-shaped values in a file, with the line of the first one when there is one."""
    from ce_redact import credential_literals
    text = _text(data)
    found = credential_literals(text)
    if not found:
        return []
    line = next((n for n, l in enumerate(text.splitlines(), 1) if credential_literals(l)), None)
    return found + (['line ' + str(line)] if line else [])


def filename(name: str) -> str:
    """The name Telegram shows: the file's own name when it is plain, else a safe stand-in."""
    if NAME.fullmatch(name):
        return name
    cleaned = re.sub(r'[^A-Za-z0-9._+-]+', '_', name).strip('._') or 'file'
    return ('file-' + cleaned)[:120] if not cleaned[:1].isalnum() else cleaned[:120]


def sealed(data: bytes) -> int:
    """A memory file holding exactly `data`, sealed against any change."""
    import fcntl
    fd = os.memfd_create('ce-delivery', os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        fcntl.fcntl(fd, fcntl.F_ADD_SEALS,
                    fcntl.F_SEAL_WRITE | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SEAL)
        return fd
    except BaseException:
        os.close(fd)
        raise


def main(argv=None) -> int:
    """`python3 -I ce_delivery.py read PATH`: run as the owner (as_owner); the file on stdout, or a refusal
    as one JSON line on stderr and exit 3."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 2 or argv[0] != 'read':
        print('usage: ce_delivery.py read PATH', file=sys.stderr)
        return 2
    try:
        data, _ = read(argv[1], pathlib.Path(os.path.expanduser('~')))
    except Refused as e:
        print(json.dumps({'refused': str(e)}), file=sys.stderr)
        return 3
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()
    return 0


if __name__ == '__main__':
    sys.exit(main())
