"""Root-only devpts lifecycle for confined owner units.

PrivateDevices shares the host's devpts. Prepare a fresh instance in PID1's mount
namespace before systemd builds the owner's private /dev; bind both pts and ptmx.
The staging parent is root-only, so another owner unit cannot reopen these PTYs
through the source path. The helper accepts a unit name, never a path or command.
Failure leaves a private record and mountpoint for diagnosis; cleanup never recurses.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import pathlib
import re
import stat
import subprocess
import sys

BASE = pathlib.Path('/run/ce-owner-pts')
TRUSTED_UID = 0
UNIT = re.compile(r'(?:orca-serve|(?:ce|run)-[A-Za-z0-9][A-Za-z0-9_-]{0,120})\.service\Z')
HELPER = '/usr/local/lib/ce-dev/bin/ce-owner-pts'
ENV = {'PATH': '/usr/bin', 'LANG': 'C', 'LC_ALL': 'C'}


def unit_name(unit):
    if not isinstance(unit, str) or not UNIT.fullmatch(unit):
        raise ValueError('Expected an OS, Orca or transient run service name.')
    return unit


def properties(unit='%n'):
    """%n is for unit files only; D-Bus transient properties require the literal name."""
    if unit != '%n':
        unit = unit_name(unit if unit.endswith('.service') else unit + '.service')
    source = str(BASE / unit)
    # Explicit binds are also applied to '+' commands. Sources must be optional
    # until prepare creates them. A failed prepare blocks ExecStart. nsenter puts
    # preparation/cleanup in PID1's mount namespace, outside those temporary binds.
    helper = '+/usr/bin/nsenter --mount=/proc/1/ns/mnt -- /usr/bin/python3 -I ' + HELPER
    return [f'ExecStartPre={helper} prepare {unit}',
            f'BindPaths=-{source}:/dev/pts -{source}/ptmx:/dev/ptmx',
            f'ExecStopPost={helper} cleanup {unit}']


def resolve_properties(props, unit):
    """Resolve only our fixed template, preserving every other property verbatim."""
    replacements = dict(zip(properties(), properties(unit)))
    return [replacements.get(p, p) for p in props]


def trusted(info, *, directory=False, private=False):
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if (not kind(info.st_mode) or info.st_uid != TRUSTED_UID
            or info.st_mode & (0o077 if private else 0o022)
            or (not directory and info.st_nlink != 1)):
        raise ValueError('Unsafe owner-PTY staging object; retained for inspection.')


@contextlib.contextmanager
def locked_base(create):
    parent = os.open(BASE.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    base = lock = None
    try:
        trusted(os.fstat(parent), directory=True)
        if create:
            try: os.mkdir(BASE.name, 0o700, dir_fd=parent)
            except FileExistsError: pass
        try: base = os.open(BASE.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
        except FileNotFoundError:
            if create: raise
            yield None
            return
        trusted(os.fstat(base), directory=True, private=True)
        lock = os.open('.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                       0o600, dir_fd=base)
        trusted(os.fstat(lock), private=True)
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield base
    finally:
        for fd in (lock, base, parent):
            if fd is not None: os.close(fd)


def record(base, unit, value=None, *, create=False):
    flags = os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    flags |= os.O_RDONLY if value is None else os.O_WRONLY
    if create: flags |= os.O_CREAT | os.O_EXCL
    fd = os.open(unit + '.json', flags, 0o600, dir_fd=base)
    with os.fdopen(fd, 'rb' if value is None else 'wb') as stream:
        trusted(os.fstat(stream.fileno()), private=True)
        if value is None:
            raw = stream.read(4097)
            if len(raw) > 4096: raise ValueError('Oversized owner-PTY record.')
            doc = json.loads(raw)
            if not isinstance(doc, dict) or doc.get('unit') != unit:
                raise ValueError('Mismatched owner-PTY record.')
            return doc
        stream.write((json.dumps(value, sort_keys=True) + '\n').encode())
        stream.truncate()
        stream.flush()
        os.fsync(stream.fileno())


def exists(base, name):
    try: os.stat(name, dir_fd=base, follow_symlinks=False)
    except FileNotFoundError: return False
    return True


def mount_rows(unit):
    path = str(BASE / unit)
    return [line.split() for line in pathlib.Path('/proc/self/mountinfo').read_text().splitlines()
            if line.split()[4] == path]


def mounted_device(base, unit):
    rows = mount_rows(unit)
    if (len(rows) != 1 or rows[0][rows[0].index('-') + 1] != 'devpts'
            or not {'nosuid', 'noexec'} <= set(rows[0][5].split(','))):
        raise ValueError('Expected one private devpts mount; retained for inspection.')
    info = os.stat(unit, dir_fd=base, follow_symlinks=False)
    trusted(info, directory=True)
    ptmx = os.stat(unit + '/ptmx', dir_fd=base, follow_symlinks=False)
    if (info.st_dev == os.stat('/dev/pts').st_dev or not stat.S_ISCHR(ptmx.st_mode)
            or ptmx.st_dev != info.st_dev or stat.S_IMODE(ptmx.st_mode) != 0o666
            or os.major(ptmx.st_rdev) != 5 or os.minor(ptmx.st_rdev) != 2):
        raise ValueError('Private devpts/ptmx validation failed; retained for inspection.')
    return info.st_dev


def mount(base, unit):
    subprocess.run(['/usr/bin/mount', '--no-canonicalize', '--no-mtab', '-t', 'devpts', '-o',
                    'newinstance,ptmxmode=0666,mode=0600,nosuid,noexec', 'devpts',
                    '/proc/self/fd/' + str(base) + '/' + unit], pass_fds=(base,), env=ENV,
                   stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=10)


def unmount(base, unit):
    subprocess.run(['/usr/bin/umount', '--no-canonicalize', '--', '/proc/self/fd/' + str(base) + '/' + unit],
                   pass_fds=(base,), env=ENV, stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=10)


def prepare(unit):
    unit = unit_name(unit)
    with locked_base(True) as base:
        if exists(base, unit) or exists(base, unit + '.json'):
            raise ValueError('Owner-PTY state already exists; inspect it before restarting ' + unit)
        doc = {'unit': unit, 'phase': 'preparing'}
        record(base, unit, doc, create=True)
        try:
            os.mkdir(unit, 0o755, dir_fd=base)
            mount(base, unit)
            doc.update(phase='mounted', device=mounted_device(base, unit))
            record(base, unit, doc)
        except Exception as error:
            doc.update(phase='prepare-failed', error=type(error).__name__)
            record(base, unit, doc)
            raise


def cleanup(unit):
    unit = unit_name(unit)
    with locked_base(False) as base:
        if base is None: return
        if not exists(base, unit) and not exists(base, unit + '.json'): return
        doc = record(base, unit)
        if doc.get('phase') not in ('mounted', 'cleanup-failed') or type(doc.get('device')) is not int:
            raise ValueError('Incomplete owner-PTY preparation; retained for inspection.')
        try:
            if mounted_device(base, unit) != doc['device']:
                raise ValueError('Owner-PTY mount identity changed; retained for inspection.')
            unmount(base, unit)
            if mount_rows(unit): raise ValueError('Owner-PTY mount remains after unmount.')
            # Never remove a linked or nonempty staging directory, or an unknown mount.
            trusted(os.stat(unit, dir_fd=base, follow_symlinks=False), directory=True)
            os.rmdir(unit, dir_fd=base)
            os.unlink(unit + '.json', dir_fd=base)
        except Exception as error:
            doc.update(phase='cleanup-failed', error=type(error).__name__)
            record(base, unit, doc)
            raise


def main(argv=None):
    args = sys.argv[1:] if argv is None else list(argv)
    if os.geteuid() != 0: raise ValueError('Owner-PTY lifecycle requires root.')
    if len(args) != 2 or args[0] not in ('prepare', 'cleanup'):
        raise ValueError('Expected prepare or cleanup and one service name.')
    (prepare if args[0] == 'prepare' else cleanup)(args[1])
    return 0
