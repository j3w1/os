"""The private viewer's TLS certificates on dev (PES #147, docs/site/BROWSER-UI.md).

ce_core.VIEWER_TLS_DIR (/var/lib/ce-browser-tls), root's, mode 0700, holds one directory per label:

    dev/       the private name (ce_core.VIEWER_NAME), signed through ce-edge
        <digest>/fullchain.pem, privkey.pem    root's, mode 0600
        current -> <digest>                     switched atomically

install() writes a new version, then switches `current` to it: a reader sees the old pair or the new one, never half of
each. It keeps the version it replaced (a reader may still have it open) and removes older ones. current() is what the
TLS terminator reads, describe() what `viewer status` shows. The viewer command validates a certificate before it
installs it; nothing here prints a key.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import os
import pathlib
import re
import shutil
import stat
import subprocess
import tempfile

import ce_browser_instances as instances
from ce_core import VIEWER_TLS_DIR, atomic, capture

LABELS = ('dev',)
CHAIN, KEY, CURRENT = 'fullchain.pem', 'privkey.pem', 'current'
#: The uid that must own the directories and files: root. Tests point it at themselves.
OWNER_UID = 0
VERSION = re.compile(r'[0-9a-f]{20}\Z')


def name_label(name):
    """Resolve the one private certificate slot."""
    if name == instances.UNIFIED_VIEWER_NAME:
        return 'dev'
    raise ValueError('unknown private viewer name')


def label_dir(label, root=None) -> pathlib.Path:
    if label not in LABELS:
        raise ValueError('unknown certificate label ' + repr(label))
    return pathlib.Path(root or VIEWER_TLS_DIR) / label


def _private_dir(path: pathlib.Path) -> None:
    """A directory only its owner may enter: made 0700, or refused when it is a link or someone else's."""
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        pass
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != OWNER_UID:
        raise ValueError(str(path) + ' must be a directory of uid ' + str(OWNER_UID) + ', not a link')
    if stat.S_IMODE(st.st_mode) != 0o700:
        os.chmod(path, 0o700)


def install(label, chain_pem: str, key_pem: str, root=None) -> pathlib.Path:
    """Write the chain and its key as a new version of `label`, then point `current` at it. Returns the version."""
    if '-----BEGIN CERTIFICATE-----' not in chain_pem or not re.search(r'-----BEGIN [A-Z ]*PRIVATE KEY-----', key_pem):
        raise ValueError('install takes a PEM certificate chain and a PEM private key')
    _private_dir(pathlib.Path(root or VIEWER_TLS_DIR))
    here = label_dir(label, root)
    _private_dir(here)
    link = here / CURRENT
    if (link.exists() or link.is_symlink()) and not link.is_symlink():
        raise ValueError(str(link) + ' is not a link; inspect it before installing')
    previous = os.readlink(link) if link.is_symlink() else None
    digest = hashlib.sha256(chain_pem.encode()).hexdigest()[:20]
    version = here / digest
    _private_dir(version)
    atomic(version / KEY, key_pem, 0o600)
    atomic(version / CHAIN, chain_pem, 0o600)
    if previous == digest:
        return version          # the current version again: nothing is replaced, so nothing older goes either
    tmp = here / ('.' + CURRENT + '-new')
    tmp.unlink(missing_ok=True)
    tmp.symlink_to(digest)
    os.replace(tmp, link)
    for old in here.iterdir():
        if old.name not in (digest, previous) and VERSION.match(old.name) and old.is_dir() and not old.is_symlink():
            shutil.rmtree(old)
    return version


def _stage_file(directory: pathlib.Path, name: str, text: str) -> str:
    fd, tmp = tempfile.mkstemp(prefix='.' + name + '.', dir=directory)
    try:
        with os.fdopen(fd, 'w') as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return tmp


def install_pair(directory: pathlib.Path, chain_pem: str, key_pem: str) -> pathlib.Path:
    """Write fullchain.pem and privkey.pem into a direct target folder (/etc/ce-edge/certs/<name>/).

    Both temporary files are written and synced before either target path changes, then renamed key first.
    A write failure leaves the existing pair untouched; a stop between the two renames leaves the received
    pair in the pending store for the next renewal run to complete.
    """
    if '-----BEGIN CERTIFICATE-----' not in chain_pem or not re.search(r'-----BEGIN [A-Z ]*PRIVATE KEY-----', key_pem):
        raise ValueError('install takes a PEM certificate chain and a PEM private key')
    target = pathlib.Path(directory)
    _private_dir(target.parent)
    _private_dir(target)
    key_tmp = chain_tmp = None
    try:
        key_tmp = _stage_file(target, KEY, key_pem)
        chain_tmp = _stage_file(target, CHAIN, chain_pem)
        os.replace(key_tmp, target / KEY)
        key_tmp = None
        os.replace(chain_tmp, target / CHAIN)
        chain_tmp = None
    finally:
        for tmp in (key_tmp, chain_tmp):
            if tmp is not None:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
    return target


def pair_current(directory: pathlib.Path) -> dict | None:
    """Return {'chain', 'key'} for a direct target folder when owned by OWNER_UID with strict modes."""
    target = pathlib.Path(directory)
    try:
        st = os.lstat(target)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != OWNER_UID or stat.S_IMODE(st.st_mode) != 0o700:
            return None
        out = {}
        for key, name in (('chain', CHAIN), ('key', KEY)):
            p = target / name
            fst = os.lstat(p)
            if not stat.S_ISREG(fst.st_mode) or fst.st_uid != OWNER_UID or fst.st_mode & 0o077:
                return None
            out[key] = p
        return out
    except OSError:
        return None


def current(label, root=None) -> dict | None:
    """{'chain', 'key': paths, 'version': digest} of the version `current` names, or None when there is none or it is
    not exactly what install() writes (a link to a version directory, regular files of OWNER_UID, mode 0600)."""
    here = label_dir(label, root)
    try:
        target = os.readlink(here / CURRENT)
    except OSError:
        return None
    if not VERSION.match(target):
        return None
    for directory in (pathlib.Path(root or VIEWER_TLS_DIR), here, here / target):
        try:
            st = os.lstat(directory)
        except OSError:
            return None
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != OWNER_UID or stat.S_IMODE(st.st_mode) != 0o700:
            return None
    out = {'version': target}
    for key, name in (('chain', CHAIN), ('key', KEY)):
        path = here / target / name
        try:
            st = os.lstat(path)
        except OSError:
            return None
        if not stat.S_ISREG(st.st_mode) or st.st_uid != OWNER_UID or st.st_mode & 0o077:
            return None
        out[key] = path
    return out


def _openssl_time(value: str) -> dt.datetime:
    """openssl's `notAfter=Oct  5 03:12:00 2026 GMT` as an aware datetime."""
    return dt.datetime.strptime(' '.join(value.split()), '%b %d %H:%M:%S %Y %Z').replace(tzinfo=dt.timezone.utc)


def describe(chain, now=None) -> dict | None:
    """What the first certificate of a chain file says: {'not_before', 'not_after' (ISO), 'names' (its DNS names),
    'days_left', 'lifetime_days'}; None when openssl cannot read it."""
    rc, out = capture(['openssl', 'x509', '-in', str(chain), '-noout', '-startdate', '-enddate', '-ext',
                       'subjectAltName'], stdin=subprocess.DEVNULL)
    if rc:
        return None
    dates = dict(line.split('=', 1) for line in out.splitlines() if line.startswith(('notBefore=', 'notAfter=')))
    try:
        start, end = _openssl_time(dates['notBefore']), _openssl_time(dates['notAfter'])
    except (KeyError, ValueError):
        return None
    now = now or dt.datetime.now(dt.timezone.utc)
    san = re.split(r'X509v3 Subject Alternative Name:[^\n]*\n', out, maxsplit=1)
    alternatives = [v.strip() for v in san[1].strip().split(',')] if len(san) == 2 else []
    return {'not_before': start.isoformat(), 'not_after': end.isoformat(),
            'names': re.findall(r'DNS:([^,\s]+)', out), 'days_left': (end - now).days,
            'lifetime_days': (end - start).days,
            'dns_only': bool(alternatives) and all(v.startswith('DNS:') for v in alternatives)}
