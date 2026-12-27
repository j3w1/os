"""`omctl secrets backup`: an encrypted backup of the Password Manager's local store, and its restore (PES #149, R14).

The local store (ce_pm_store: /var/lib/ce-secrets-broker/pm/store.json) is the only copy on dev of the passwords that
are not synced. A backup publishes one encrypted copy of it to the ce-password-manager branch of the private OM Hermes
state repository, beside the OM Browser backups, and only when the owner runs it (OD10):

    sudo omctl secrets backup            the plan: the store's generation and the changes since the last backup
    sudo omctl secrets backup apply      capture, encrypt, publish, read back, record

The store's document is read under the broker's write lock (ce_pm_store.Store.snapshot), so no write is half in it. A
store in a refused state (missing, corrupt, from a newer release, not set up) or a broker journal with an open entry
(an Infisical write whose outcome is unknown) is refused. One tar stream (manifest.json, then store.json from memory)
goes through zstd and age, to age_recipient in /etc/ce-dev/hermes.json, straight into a .part file that is synced
and renamed: nothing unencrypted touches the disk. The manifest inside the encryption names the store's id and
generation and each member's SHA-256 and size; the record beside the payload holds numbers only.

Publishing is the OM Browser lane's code with this lane (ce_browser_preserve.Lane): its own branch with no history, its
own root-only checkout and pending-publish marker, the same deploy key, pinned host key, LFS endpoint and cap; main and
ce-browser are never touched. Only once a fresh clone has read the payload back is the backup recorded and
/var/lib/ce-secrets-broker/pm/backup.json written; the store counts the changes after it (pending_changes), so an
unverified publish never counts as backed up.

The recovery identity never comes to this machine. Restore is the OM Hermes arrangement (docs/agents/HERMES.md): a one-use
transport key here, decryption and re-encryption on your workstation (machines/windows/Export-BrowserRestore.ps1 -Store password-manager).

    sudo omctl secrets backup restore [--payload NAME]                         the published backups; the steps
    sudo omctl secrets backup restore --import-prepare                         a transport key; its recipient
    sudo omctl secrets backup restore --import FILE --target scratch [apply]   decrypt and verify, in memory
    sudo omctl secrets backup restore --import FILE --target live apply        replace the live store

Every import is verified in memory: each member against the manifest, the store's own integrity check, its id and
generation, and the live store's digest when both are the same store at the same generation. A scratch import keeps
only that verdict. A live import asks the owner to type RESTORE-PASSWORD-MANAGER, then, under the broker's write lock,
copies the live store into a dated root-only rollback folder (never deleted) and replaces it atomically. A transport
key that decrypted for an apply is destroyed, whatever follows.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import hmac
import io
import json
import os
import pathlib
import re
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import threading
import time
import uuid

import ce_pm_store as pms
import ce_secrets as s
from ce_core import (DEV_HOST, WORKSTATIONS, preserve_ce_version, preserve_destroy_transport, preserve_open_import,
                     preserve_read_transport, preserve_room_line, preserve_root_dir, preserve_state_settings,
                     preserve_tool_env, require_host)
from ce_dev import model
from ce_dev.style import echo

#: Root-only: the lane's records, the transport key and the rollback copies of live imports.
STATE = pathlib.Path('/var/lib/ce-dev/password-manager')
KIND = 'ce-password-manager-backup'
RECORD_KIND = 'ce-password-manager-backup-record'
MANIFEST = 'manifest.json'
#: The one member beside the manifest: the store's document, exactly as ce_pm_store wrote it.
MEMBER = pms.STORE
MEMBERS = (MEMBER,)
MANIFEST_LIMIT = 64 * 1024
#: What a backup leaves free in the checkout beyond twice its own size (the payload and its Git LFS copy).
MARGIN = 64 * 1024 ** 2
TRANSPORT_TTL = 24 * 3600
CONFIRM = 'RESTORE-PASSWORD-MANAGER'
BACKUP_SCHEMA = 1
COMMAND = 'sudo omctl secrets backup'
RESTORE = COMMAND + ' restore'
PREPARE = RESTORE + ' --import-prepare'
DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
HEX40 = re.compile(r'[0-9a-f]{40}\Z')
HEX64 = re.compile(r'[0-9a-f]{64}\Z')
NO_RECIPIENT = ('No recovery recipient is configured: put the public age1... line of your recovery identity into '
                'age_recipient in /etc/ce-dev/hermes.json (sudo vim /etc/ce-dev/hermes.json; the same recipient '
                'OM Hermes preservation and OM Browser backups use). Make a classic X25519 recovery identity on '
                + (' or '.join(WORKSTATIONS) or 'your workstation') + ' and keep it off ' + DEV_HOST
                + ': never only in this Password Manager, whose backup it opens (docs/agents/HERMES.md, setup step 6). Nothing was backed up.')


class Refused(model.Refused):
    """Refused, nothing changed: exit 3."""


class Unverified(ValueError):
    """The backup is published but was not read back: an error (exit 2), never a refusal."""


# ---------- the lane: the ce-password-manager branch of the state repository ----------

BRANCH = FOLDER = pms.BACKUP_BRANCH
PAYLOADS = FOLDER + '/payload'
README = f"""# Password Manager backups

This branch of the OM Hermes preservation repository holds encrypted backups of the OS Password Manager's local
store on {DEV_HOST}. Only `sudo omctl secrets backup apply` writes it; it never touches OM Hermes's branch
(main) or the OM Browser backups (ce-browser).

- `payload/<UTC time>.tar.zst.age` (Git LFS): one backup, age-encrypted to the owner's recovery recipient. It holds
  the store's document (every account, its password history and Default, notes, TOTP seeds, proposals and sync
  settings) and a manifest with the store's id, generation and each member's SHA-256.
- `payload/<UTC time>.json`: that backup in numbers only (generation, counts, sizes) and the SHA-256 of the
  encrypted file, which is also its LFS object id.

Cost: GitHub meters Git LFS storage and bandwidth, and a history rewrite never frees storage. Every backup adds its
whole encrypted size for good. A backup refuses when the repository would pass `lfs_cap_bytes` less a reserve kept
for OM Hermes (twice its payload on its branch).

Restore: the recovery identity never goes to {DEV_HOST} (docs/secure/SECRETS.md):

    sudo omctl secrets backup restore --import-prepare        # a one-use transport key; prints its recipient
    pwsh -NoProfile -File .\\machines\\windows\\Export-BrowserRestore.ps1 -Store password-manager -Recipient <age1...> -Identity <file> -Out <file> -Repository "<your state repository>" -Apply
    Use state_repo in /etc/ce-dev/hermes.json for the repository.
    sudo omctl secrets backup restore --import <file> --target scratch       # then --target live apply
"""


def repo_dir() -> pathlib.Path:
    import ce_hermes_paths as hp
    return hp.PRESERVE / 'pm-repo'


def pending_path() -> pathlib.Path:
    """The backup commit a push may have landed that is not yet read back and recorded."""
    import ce_hermes_paths as hp
    return hp.PRESERVE / 'pm-publishing.json'


_LANE = None


def lane():
    """This lane, for ce_browser_preserve's publish, resume and reconcile code (imported when first used, so status
    stays light)."""
    global _LANE
    if _LANE is None:
        import ce_browser_preserve as P
        _LANE = P.Lane(BRANCH, FOLDER, lambda: repo_dir(), lambda: pending_path(), lambda row: record(row),
                       verified=lambda repo, commit, names: mark_backed_up(repo, commit))
    return _LANE


@contextlib.contextmanager
def lane_refusals():
    """A refusal of the lane code or of the OM Hermes preservation code, said as this command's own."""
    import ce_browser_preserve as P
    import ce_hermes_preserve as pr
    try:
        yield
    except (P.Refused, pr.Refused) as e:
        raise Refused(str(e)) from None
    except P.Unverified as e:
        raise Unverified(str(e)) from None


# ---------- small seams ----------

def program(name: str) -> str:
    return shutil.which(name) or '/usr/bin/' + name


tool_env = preserve_tool_env


ce_version = preserve_ce_version


def utc(t=None) -> str:
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() if t is None else t))


def size_text(n) -> str:
    return '%.1f KiB' % (n / 1024) if n < 1024 ** 2 else '%.1f MiB' % (n / 1024 ** 2)


def store() -> pms.Store:
    return pms.Store()


def is_root() -> bool:
    return os.geteuid() == 0


def owner_recipient(settings) -> str:
    """The owner's recovery recipient: age_recipient in /etc/ce-dev/hermes.json (root-only)."""
    import ce_hermes_paths as hp
    recipient = settings.get('age_recipient') or ''
    if not hp.AGE_RECIPIENT.fullmatch(recipient):
        raise Refused(NO_RECIPIENT)
    return recipient


def state_settings() -> dict:
    return preserve_state_settings(refused_cls=Refused)


# ---------- root-only state: records, the transport key, rollback copies ----------

def records() -> pathlib.Path:
    return STATE / 'preservation.jsonl'


def transport_dir() -> pathlib.Path:
    return STATE / 'import'


def rollback_root() -> pathlib.Path:
    return STATE / 'restore-rollback'


def root_dir(path: pathlib.Path) -> pathlib.Path:
    """A folder that is root's alone (0700), created when missing; a link or anyone else's is refused."""
    return preserve_root_dir(path, refused_cls=Refused)


def record(row: dict):
    """Private metadata. Only the local commit row carries the digest of the entire snapshot."""
    root_dir(STATE)
    row = dict(row, at=utc())
    fd = os.open(records(), os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, 'a') as f:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1 or info.st_mode & 0o077:
            raise Refused('The backup record is not a private file. Inspect ' + str(records()) + '.')
        f.write(json.dumps(row, sort_keys=True) + '\n')


def rows() -> list:
    try:
        lines = records().read_text().splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        with contextlib.suppress(ValueError):
            row = json.loads(line)
            if isinstance(row, dict):
                out.append(row)
    return out


def committed(repo, commit) -> dict | None:
    """What the backup commit `commit` holds, as recorded when it was made: store id, generation, digest."""
    for row in reversed(rows()):
        if (row.get('kind') == 'commit' and row.get('commit') == commit
                and row.get('repo') == repo and row.get('branch') == BRANCH):
            return row
    return None


def last_backup(repo) -> dict | None:
    """The newest backup row with what its commit holds; None before the first backup apply."""
    for row in reversed(rows()):
        if row.get('kind') == 'backup' and repo and row.get('repo') == repo and row.get('branch') == BRANCH:
            facts = committed(repo, row.get('commit')) or {}
            return {'result': row.get('result'), 'commit': row.get('commit'), 'at': row.get('at'),
                    'generation': facts.get('generation'), 'sha256': facts.get('sha256'),
                    'encrypted_bytes': facts.get('encrypted_bytes'), 'created_at': facts.get('created_at')}
    return None


# ---------- the live store: its state, backup.json, the broker journal ----------

def live_facts(st) -> dict:
    """The live store's state and, when it reads, its id, generation and counts; never a value."""
    try:
        raw = st.raw()
        document = pms.decode(raw)
    except s.Coded as e:
        return {'state': e.code}
    except (OSError, s.Refusal):
        return {'state': 'refused'}
    return dict(counts(document['body']), state='ok', store_id=document['store_id'],
                generation=document['generation'], schema_version=document['schema_version'],
                store_sha256=hashlib.sha256(raw).hexdigest())


def counts(body) -> dict:
    accounts = {name: len(part['accounts']) for name, part in body['partitions'].items()}
    entries = sum(len(a['history']) for part in body['partitions'].values() for a in part['accounts'].values())
    return {'accounts': accounts, 'entries': entries}


def store_refusal(code) -> str:
    return {'store_not_initialized': 'There is no Password Manager store to back up yet: sudo omctl secrets adopt '
                                     'apply. Nothing was backed up.',
            'store_missing': 'The Password Manager store is missing although it was set up: restore it from a backup ('
                             + RESTORE + '). Nothing was backed up.',
            'store_corrupt': 'The Password Manager store failed its integrity check, so it is not backed up: restore it '
                             'from a backup (' + RESTORE + '). Nothing was backed up.',
            'store_newer': 'The Password Manager store is from a newer OS release; back it up with that release. '
                           'Nothing was backed up.',
            'busy': 'The broker\'s write lock stayed busy; run the backup again. Nothing was backed up.'}.get(
        code, 'The Password Manager store cannot be read (' + str(code) + '); nothing was backed up.')


def open_journal_entries() -> int:
    """How many broker journal entries are open (pending, unknown or interrupted Infisical writes). An unreadable
    journal is refused: it may hold an unknown outcome."""
    import ce_password_manager as pm
    try:
        journal = pm.Journal(None, None)
    except (OSError, s.Refusal):
        raise Refused('The broker journal cannot be read, so it may hold a write whose outcome is unknown; nothing was '
                      'backed up. Inspect it: sudo omctl secrets tree password-manager.') from None
    return sum(1 for e in journal.entries if e.get('status') in pm.OPEN)


def journal_refusal(n) -> str:
    return ('The broker journal holds ' + str(n) + ' open entr' + ('y' if n == 1 else 'ies') + ' (an Infisical write '
            'whose outcome is unknown): settle ' + ('it' if n == 1 else 'them') + ' first (omctl secrets tree '
            'password-manager lists unresolved writes; the owner\'s next write with --acknowledge-unknown or a sync '
            'settles one). Nothing was backed up.')


def store_folder(st, create=False) -> pathlib.Path:
    """The store's folder, the broker's and root's alone (0700, no link); created on a fresh machine only."""
    for path in (st.base, st.folder):
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            if path == st.base or not create:
                raise Refused(str(path) + ' does not exist: it is the secrets broker\'s state folder, made by the '
                              'release install. Nothing was changed.') from None
            os.mkdir(path, 0o700)
            info = os.lstat(path)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise Refused(str(path) + ' is not a private folder of this account; nothing was changed.')
    return st.folder


def read_backed_up(st=None) -> dict | None:
    """backup.json: the store generation the owner last backed up, as the lane wrote it; None when absent or not
    one this release wrote."""
    st = st or store()
    try:
        fd = os.open(st.folder / pms.BACKUP, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return None
    with os.fdopen(fd, 'rb') as f:
        info = os.fstat(fd)
        # A replace leaves an open reader's file at link count 0: only a second link is refused.
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink > 1
                or info.st_mode & 0o077):
            return None
        raw = f.read(4097)
    try:
        doc = json.loads(raw) if len(raw) <= 4096 else None
    except ValueError:
        return None
    if (not isinstance(doc, dict) or doc.get('schema_version') != BACKUP_SCHEMA
            or 'commit' not in doc or 'sha256' not in doc or (doc['commit'] is None) != (doc['sha256'] is None)
            or not isinstance(doc.get('store_id'), str) or not pms.UUID4.fullmatch(doc['store_id'])
            or type(doc.get('generation')) is not int or doc['generation'] < 1 or not isinstance(doc.get('at'), str)
            or not (doc.get('commit') is None or isinstance(doc['commit'], str) and HEX40.fullmatch(doc['commit']))
            or not (doc.get('sha256') is None or isinstance(doc['sha256'], str) and HEX64.fullmatch(doc['sha256']))):
        return None
    return doc


def write_backed_up(st, store_id, generation, commit, sha256, *, repo=None):
    """backup.json, root 0600, replaced atomically with the destination and verified store generation, all
    nonsecret (sha256 is the encrypted payload's, its LFS object id)."""
    repo = repo or state_settings()['state_repo']
    folder = store_folder(st)
    data = (json.dumps({'schema_version': BACKUP_SCHEMA, 'repo': repo, 'branch': BRANCH,
                        'store_id': store_id, 'generation': generation, 'at': utc(),
                        'commit': commit, 'sha256': sha256}, sort_keys=True, separators=(',', ':')) + '\n').encode()
    temporary = folder / ('.backup.' + uuid.uuid4().hex + '.tmp')
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, folder / pms.BACKUP)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise
    sync_dir(folder)


def sync_dir(path):
    fd = os.open(path, DIR)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def pending_changes(facts, backed) -> int | None:
    """Count from a verified backup or a file restore of this store. A restore alone is no proof of publication."""
    if facts.get('state') != 'ok' or not backed or backed['store_id'] != facts['store_id']:
        return None
    return max(facts['generation'] - backed['generation'], 0)


def mark_backed_up(repo, commit):
    """After a verified read-back of `commit` (this run's, or one an earlier run left unverified): backup.json names
    the generation that commit holds, as recorded when it was made. A failure here is an error, and the
    pending-publish marker stays, so the next backup apply reads it back and writes this again."""
    facts = committed(repo, commit)
    if not facts or not pms.UUID4.fullmatch(str(facts.get('store_id'))) or type(facts.get('generation')) is not int:
        echo('! ' + commit[:12] + ' is read back, but this machine has no record of the generation it holds, so '
             'backup.json is unchanged.')
        return
    st = store()
    # A verified retry belongs in the audit even when only a newer snapshot can update the count.
    try:
        # A restore can replace the bytes without changing the store id or generation.
        with st.locked():
            current = live_facts(st)
            if facts.get('store_sha256') and current.get('store_sha256') == facts['store_sha256']:
                write_backed_up(st, facts['store_id'], facts['generation'], commit, facts.get('sha256'), repo=repo)
            else:
                echo('The verified snapshot differs from the live store. Keeping the current backup count.')
    except (OSError, Refused, s.Coded) as e:
        raise ValueError(BRANCH + ' holds ' + commit[:12] + ' and it was read back, but ' + str(st.folder / pms.BACKUP)
                         + ' could not be written (' + type(e).__name__ + '), so status does not count it yet. Run '
                         + COMMAND + ' apply again: it reads the commit back and writes it.') from None
    for partition in pms.PARTITIONS:
        st.audit({'at': utc(), 'principal': None, 'mode': 'backup', 'op': 'pm.backup', 'action': 'backup',
                  'partition': partition, 'outcome': 'ok'}, stream='changes')


# ---------- the capture: under the broker's write lock, into memory ----------

def capture(st) -> dict:
    """The store's document, its facts and the manifest, read under the broker's write lock with the journal
    checked under the same lock; refused while the store is in a refused state or the journal holds an open entry."""
    try:
        with st.locked():
            opened = open_journal_entries()
            if opened:
                raise Refused(journal_refusal(opened))
            raw, _ = st.snapshot()
    except s.Coded as e:
        raise Refused(store_refusal(e.code)) from None
    document = pms.decode(raw)
    facts = counts(document['body'])
    manifest = {'schema': 1, 'kind': KIND, 'created_at': utc(), 'host': socket.gethostname(),
                'ce_version': ce_version(), 'store_id': document['store_id'], 'generation': document['generation'],
                'store_schema': document['schema_version'], 'written_at': document['written_at'],
                'accounts': facts['accounts'], 'entries': facts['entries'],
                'members': [{'name': MEMBER, 'sha256': hashlib.sha256(raw).hexdigest(), 'size': len(raw)}]}
    document = None
    return {'manifest': manifest, 'members': {MEMBER: raw}}


def tar_info(name: str, size: int) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type, info.mode, info.size, info.mtime = tarfile.REGTYPE, 0o600, size, int(time.time())
    info.uid = info.gid = 0
    info.uname = info.gname = ''
    return info


def stream(out_fd: int, made: dict, recipient: str):
    """manifest.json, then each member from memory, as one tar stream through zstd and age straight into out_fd."""
    age = subprocess.Popen([program('age'), '--encrypt', '--recipient', recipient], stdin=subprocess.PIPE, stdout=out_fd,
                           stderr=subprocess.PIPE, env=tool_env())
    try:
        zstd = subprocess.Popen([program('zstd'), '-q', '-T0', '-c'], stdin=subprocess.PIPE, stdout=age.stdin,
                                stderr=subprocess.PIPE, env=tool_env())
    except BaseException:
        age.kill()
        age.wait()
        raise
    age.stdin.close()
    failure = None
    try:
        with tarfile.open(fileobj=zstd.stdin, mode='w|', format=tarfile.PAX_FORMAT) as tar:
            text = (json.dumps(made['manifest'], indent=1, sort_keys=True) + '\n').encode()
            tar.addfile(tar_info(MANIFEST, len(text)), io.BytesIO(text))
            for name in MEMBERS:
                data = made['members'][name]
                # From memory into the encrypted stream, and nowhere else.
                tar.addfile(tar_info(name, len(data)), io.BytesIO(data))
                data = None
        zstd.stdin.close()
    except BaseException as e:
        failure = e
        with contextlib.suppress(OSError):
            zstd.stdin.close()
    zrc, arc = zstd.wait(), age.wait()
    zerr, aerr = zstd.stderr.read().decode(errors='replace'), age.stderr.read().decode(errors='replace')
    zstd.stderr.close()
    age.stderr.close()
    if isinstance(failure, KeyboardInterrupt):
        raise failure
    if arc or zrc:
        raise Refused('The backup could not be written: ' + ('age: ' + aerr.strip()[-200:] if arc else 'zstd: '
                      + zerr.strip()[-200:]) + '. Nothing was kept.')
    if failure is not None:
        raise Refused('The backup could not be written (' + type(failure).__name__ + '). Nothing was kept.') from None


def write_payload(dir_fd: int, name: str, made: dict, recipient: str) -> dict:
    """The capture, streamed encrypted into `name` in the open folder through name.part (O_EXCL, 0600, synced, then
    renamed). Returns the encrypted file's SHA-256 and size. A failure leaves neither file."""
    import ce_browser_preserve as P
    part = name + '.part'
    created = False
    try:
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dir_fd)
        created = True
        try:
            stream(fd, made, recipient)
            os.fsync(fd)
        finally:
            os.close(fd)
        digest, size = P.file_digest(part, dir_fd)
        if exists_at(dir_fd, name):
            raise Refused(name + ' appeared while the backup was written; nothing was published.')
        os.rename(part, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        created = False
        os.fsync(dir_fd)
    except BaseException:
        if created:
            with contextlib.suppress(OSError):
                os.unlink(part, dir_fd=dir_fd)
        raise
    return {'sha256': digest, 'size': size}


def exists_at(dir_fd, name) -> bool:
    try:
        os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def read_small(path, limit=4096) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(fd, 'rb') as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError('not a regular file')
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ValueError('too large')
    return data


def backup_record(manifest, enc) -> dict:
    """The record beside a payload, in the repository: numbers only, never a name, path, id or value."""
    return {'schema': 1, 'kind': RECORD_KIND, 'created_at': manifest['created_at'], 'ce_version': manifest['ce_version'],
            'generation': manifest['generation'], 'store_schema': manifest['store_schema'],
            'accounts': dict(manifest['accounts']), 'entries': manifest['entries'],
            'members': len(manifest['members']), 'bytes': sum(m['size'] for m in manifest['members']),
            'encrypted_bytes': enc['size'], 'sha256': enc['sha256']}


# ---------- backup: the plan and the publish ----------

def room_line(room) -> str:
    return preserve_room_line(room, size_text, label='backups')


def backup_main(do_apply) -> int:
    """`backup [apply]`: the plan, or the publish to the state repository's ce-password-manager branch."""
    import ce_browser_preserve as P
    import ce_hermes_paths as hp
    import ce_hermes_preserve as pr
    settings = state_settings()
    st = store()
    facts = live_facts(st)
    if facts['state'] != 'ok':
        raise Refused(store_refusal(facts['state']))
    opened = open_journal_entries()
    if opened:
        raise Refused(journal_refusal(opened))
    recipient = owner_recipient(settings)
    repo, folder = settings['state_repo'], repo_dir()
    backed, warning = destination_receipt(st, repo)
    since = pending_changes(facts, backed)
    with lane_refusals():
        pre = P.repo_preflight(settings, lane())
        room = None
        if (folder / '.git').is_dir():
            with contextlib.suppress(pr.Refused, OSError):
                pr.verify_origin(repo, folder)
                room = P.lfs_room(repo, settings, folder)
    lines = ['PASSWORD MANAGER BACKUP PLAN (to ' + repo + ', branch ' + BRANCH + ')', '',
             '  Captures           the local store (' + str(st.folder / MEMBER) + ') at generation '
             + str(facts['generation']) + ': ' + str(sum(facts['accounts'].values())) + ' accounts (prod '
             + str(facts['accounts'].get('prod', 0)) + ', dev ' + str(facts['accounts'].get('dev', 0)) + '), '
             + str(facts['entries']) + ' passwords in their histories, notes, TOTP seeds, proposals and sync settings; '
             'read under the broker\'s write lock, never written unencrypted',
             '  Last backup        ' + (warning or ('never (no verified backup of this store)' if since is None else
                                        'generation ' + str(backed['generation']) + ' at ' + backed['at']
                                        + (' (commit ' + backed['commit'][:12] + ')' if backed['commit'] else '')
                                        + ': ' + str(since) + ' change' + ('' if since == 1 else 's') + ' since')),
             '  Encrypted to       ' + recipient + ' (age_recipient in /etc/ce-dev/hermes.json): only your recovery '
             'identity opens it',
             '  Publishes          ' + PAYLOADS + '/<UTC time>.tar.zst.age (Git LFS) and its record (numbers only), on '
             + BRANCH + ' at ' + (str(pre['head'])[:12] if pre['head'] else 'a new branch') + ' ('
             + ('private' if pre['private'] else 'privacy NOT_TESTED' if pre['private'] is None else 'PUBLIC') + '); '
             + settings['branch'] + ' (OM Hermes) and ce-browser are never touched',
             room_line(room) if room else '  LFS storage        unknown until the first backup apply fetches the repository',
             '  Cost               GitHub meters LFS storage and bandwidth and never frees storage: this backup adds its '
             'whole encrypted size for good; its size is shown, and the cap checked, before anything is pushed',
             '  Counts as backed up only after a fresh clone reads it back: then ' + str(st.folder / pms.BACKUP)
             + ' names generation ' + str(facts['generation'])]
    if warning and since is not None:
        lines.append('  Changes since restore: ' + str(since))
    if since == 0 and room and same_backup(backed, facts, recipient, repo, folder, pre['head'], facts['store_sha256']):
        lines.append('  i Nothing changed since the last verified backup: apply publishes nothing unless the recovery '
                     'recipient changed.')
    lines += ['  ✕ ' + problem for problem in pre['problems']]
    echo('\n'.join(lines))
    if not do_apply:
        echo('\nNo changes made. ' + ('Resolve the items above, then run ' if pre['problems'] else 'Run ')
             + COMMAND + ' apply')
        return 1 if pre['problems'] else 0
    if not hp.DEPLOY_KEY.is_file():
        with lane_refusals():
            pr.create_deploy_key(settings, rerun=COMMAND + ' apply')
        return 1
    if pre['problems']:
        raise Refused('The backup was refused; nothing was captured or published.')
    return publish_apply(settings, recipient)


def destination_receipt(st, repo):
    backed = read_backed_up(st)
    if backed and (not repo or backed.get('repo') != repo or backed.get('branch') != BRANCH):
        return None, pms.BACKUP_WARNING
    if backed and backed['commit'] is None:
        return backed, pms.RESTORE_WARNING
    return backed, None


def same_backup(backed, manifest, recipient, repo, folder, head, store_sha256) -> bool:
    """Prove that this generation's verified payload is still on the destination branch."""
    import ce_browser_preserve as P
    import ce_hermes_preserve as pr
    if not head or not backed or not backed['commit'] or not backed['sha256']:
        return False
    commit = backed['commit']
    facts = committed(repo, commit)
    if (not facts or facts.get('recipient') != recipient or facts.get('sha256') != backed['sha256']
            or facts.get('store_sha256') != store_sha256
            or any(facts.get(k) != manifest[k] or backed[k] != manifest[k] for k in ('store_id', 'generation'))
            or not P.PAYLOAD_NAME.fullmatch(str(facts.get('payload')))
            or not P.is_ancestor(repo, folder, commit, head)):
        return False
    path = head + ':' + PAYLOADS + '/' + facts['payload']
    pointer = pr.git(repo, folder, 'show', path, check=False)
    match = pr.POINTER.fullmatch(pointer.stdout)
    if pointer.returncode or not match or match[1] != backed['sha256']:
        return False
    sidecar = pr.git(repo, folder, 'show', path.replace('.tar.zst.age', '.json'), check=False)
    try:
        doc = json.loads(sidecar.stdout)
    except ValueError:
        return False
    return sidecar.returncode == 0 and isinstance(doc, dict) and doc.get('sha256') == match[1]


def publish_apply(settings, recipient) -> int:
    import ce_browser_preserve as P
    import ce_hermes_preserve as pr
    import ce_hermes_update as upd
    repo, folder, ln = settings['state_repo'], repo_dir(), lane()
    with upd.management(), lane_refusals():
        pr.checkout(repo, BRANCH, folder)
        head = pr.remote_head(repo, BRANCH)
        P.resume(repo, folder, head, ln)
        local = P.local_head(repo, folder, ln)
        if local and local != head:
            P.reconcile(repo, folder, local, head, ln)
            head = pr.remote_head(repo, BRANCH)
        P.start_branch(repo, folder, head, ln)
        st = store()
        made = capture(st)
        m = made['manifest']
        backed, _ = destination_receipt(st, repo)
        if same_backup(backed, m, recipient, repo, folder, head, m['members'][0]['sha256']):
            made = None
            echo('Nothing changed since the last verified backup (generation ' + str(m['generation']) + '); nothing '
                 'was published.')
            return 0
        payloads = folder / PAYLOADS
        payloads.mkdir(parents=True, exist_ok=True)
        size = m['members'][0]['size']
        free = shutil.disk_usage(payloads).free
        if free < 2 * size + MARGIN:
            raise Refused('There is no room in ' + str(folder) + ' for the encrypted backup and its Git LFS copy ('
                          + size_text(free) + ' free). Nothing was backed up.')
        name = P.payload_name(payloads)
        dir_fd = os.open(payloads, DIR)
        enc = None
        try:
            enc = write_payload(dir_fd, name, made, recipient)
            made = None
            sidecar = backup_record(m, enc)
            commit, room = commit_backup(repo, settings, folder, name, enc, sidecar)
            record({'kind': 'commit', 'repo': repo, 'branch': BRANCH, 'commit': commit, 'payload': name, 'store_id': m['store_id'],
                    'store_sha256': m['members'][0]['sha256'],
                    'generation': m['generation'], 'sha256': enc['sha256'], 'encrypted_bytes': enc['size'],
                    'created_at': m['created_at'], 'recipient': recipient})
        except BaseException as e:
            made = None
            P.reset_branch(repo, folder, head, ln)
            if enc:
                P.drop_object(folder, enc['sha256'])
            with contextlib.suppress(OSError, Refused):
                record({'kind': 'backup', 'repo': repo, 'branch': BRANCH, 'result': 'failed', 'reason': type(e).__name__})
            raise
        finally:
            os.close(dir_fd)
        try:
            P.deliver(repo, folder, commit, head, [name], {'generation': m['generation'], 'sha256': enc['sha256'],
                                                           'lfs_total_bytes': room['total']}, ln)
        except (P.Refused, P.Unverified) as e:
            with contextlib.suppress(OSError, Refused):
                record({'kind': 'backup', 'repo': repo, 'branch': BRANCH, 'commit': commit, 'reason': str(e)[:300],
                        'result': 'unverified' if isinstance(e, P.Unverified) else 'not-published'})
            raise
    echo('✓ Backed up the Password Manager store at generation ' + str(m['generation']) + ' (' + str(m['entries'])
         + ' passwords in ' + str(sum(m['accounts'].values())) + ' accounts) to ' + repo + ' ' + BRANCH + ' at '
         + commit[:12] + ': ' + PAYLOADS + '/' + name + ', ' + size_text(enc['size']) + ' encrypted, SHA-256 '
         + enc['sha256'] + '; commit and object read back.')
    echo('  LFS storage now about ' + size_text(room['total']) + ' of ' + size_text(room['cap']) + ' ('
         + size_text(room['reserve']) + ' kept for OM Hermes). Restore: ' + RESTORE)
    return 0


def commit_backup(repo, settings, folder, name, enc, sidecar) -> tuple:
    """The payload (an LFS pointer once added), its record, the README and the LFS attributes, committed on the
    branch, once the cap allows it. Nothing is pushed here."""
    import ce_browser_preserve as P
    import ce_hermes_preserve as pr
    from ce_core import atomic
    atomic(folder / PAYLOADS / name.replace('.tar.zst.age', '.json'), json.dumps(sidecar, indent=1, sort_keys=True)
           + '\n', 0o644)
    atomic(folder / FOLDER / 'README.md', README, 0o644)
    atomic(folder / FOLDER / '.gitattributes', P.LFS_ATTRIBUTES, 0o644)
    pr.git(repo, folder, 'add', '-A', '--', FOLDER)
    m = pr.POINTER.fullmatch(pr.git(repo, folder, 'show', ':' + PAYLOADS + '/' + name).stdout)
    if not m or m[1] != enc['sha256']:
        raise Refused('The backup was not stored as the Git LFS object of its own SHA-256; nothing was published.')
    room = P.lfs_room(repo, settings, folder, {m[1]: int(m[2])})
    echo('  Encrypted size     ' + size_text(enc['size']) + ' (' + str(enc['size']) + ' bytes)')
    echo(room_line(room).replace('used of', 'used after it, of'))
    if room['total'] > room['allowed']:
        raise Refused('Publishing would bring LFS storage to ' + str(room['total']) + ' bytes (' + str(room['unreferenced'])
                      + ' of them in uploads no commit names), over what backups may use: lfs_cap_bytes '
                      + str(room['cap']) + ' less ' + str(room['reserve']) + ' kept for OM Hermes. Nothing was pushed; '
                      'GitHub never frees LFS storage, so review the budget before raising the cap.')
    message = ('Back up the Password Manager store ' + sidecar['created_at'] + '\n\nGeneration '
               + str(sidecar['generation']) + ', ' + str(sum(sidecar['accounts'].values())) + ' accounts, '
               + str(sidecar['entries']) + ' passwords; ' + size_text(sidecar['encrypted_bytes']) + ' encrypted; SHA-256 '
               + sidecar['sha256'] + '.\nWritten by omctl secrets backup apply.\n')
    pr.git(repo, folder, '-c', 'user.name=Password Manager backup',
           '-c', f'user.email=ce-password-manager@{DEV_HOST}.invalid', 'commit', '-q', '-F', '-', input=message)
    return pr.git(repo, folder, 'rev-parse', 'HEAD').stdout.strip(), room


# ---------- restore: the published backups and the steps ----------

def export_steps(payload='', *, repo=None) -> str:
    import ce_hermes_paths as hp
    return ('The recovery identity never comes to this machine. Re-encrypt on your workstation and import here:\n'
            '  1. ' + PREPARE + '     (a one-use transport key; prints its recipient)\n'
            '  2. On your workstation: pwsh -NoProfile -File .\\machines\\windows\\Export-BrowserRestore.ps1 -Store password-manager '
            '-Recipient <that recipient> -Identity <your recovery identity file> -Out <new file>'
            + (' -Payload ' + payload if payload else '') + hp.restore_repository_option(repo)
            + '  3. Copy <new file> here, then: ' + RESTORE + ' --import <file> --target scratch\n'
            '  4. To replace the live store: the same import with --target live apply (' + CONFIRM + ').')


def repository_restore(payload, do_apply) -> int:
    """`backup restore [--payload NAME]`: the backups on the branch, the one chosen (the newest by default), and the
    way to import it. Nothing here decrypts: the identity stays in the owner's custody."""
    import ce_browser_preserve as P
    import ce_hermes_paths as hp
    import ce_hermes_preserve as pr
    import ce_hermes_update as upd
    if payload and not P.PAYLOAD_NAME.fullmatch(payload):
        raise Refused('--payload is a backup name such as 20261016T120000Z.tar.zst.age.')
    settings = state_settings()
    repo, folder = settings['state_repo'], repo_dir()
    if not hp.DEPLOY_KEY.is_file():
        raise Refused('No preservation deploy key on this machine, so the branch cannot be listed here. The workstation step '
                      'reads the repository with your own GitHub login:\n' + export_steps(payload, repo=repo))
    with upd.management(), lane_refusals():
        pr.checkout(repo, BRANCH, folder)
        backups = P.published_backups(repo, folder, lane())
    if not backups:
        raise Refused('No Password Manager backup is published in ' + repo + ' (' + BRANCH + '); back up first: '
                      + COMMAND + ' apply.')
    names = [n for n, _ in backups]
    if payload and payload not in names:
        raise Refused(payload + ' is not on ' + BRANCH + '; it holds ' + ', '.join(names[-5:]) + '.')
    chosen = payload or names[-1]
    echo('PASSWORD MANAGER BACKUPS in ' + repo + ' (' + BRANCH + '), newest last:')
    for name, doc in backups[-10:]:
        accounts = doc.get('accounts')
        echo(('→ ' if name == chosen else '  ') + name + '  taken ' + str(doc.get('created_at')) + ', generation '
             + str(doc.get('generation')) + ', ' + (str(sum(accounts.values())) if isinstance(accounts, dict) and all(
                 type(v) is int for v in accounts.values()) else '?') + ' accounts, '
             + (size_text(doc['encrypted_bytes']) if type(doc.get('encrypted_bytes')) is int else '?') + ' encrypted')
    if do_apply:
        raise Refused('restore apply needs the owner-side re-encryption; nothing was changed.\n' + export_steps(chosen, repo=repo))
    echo('\n' + export_steps('' if chosen == names[-1] else chosen, repo=repo) + '\n\nNo changes made.')
    return 0


# ---------- the one-use transport key (the OM Hermes arrangement) ----------

def destroy_transport() -> bool:
    return preserve_destroy_transport(transport_dir())


def import_prepare() -> int:
    """`backup restore --import-prepare`: an ephemeral age key for one owner-side re-encryption, root-only, never
    printed, replacing any earlier one; only its recipient is shown. An import apply that decrypts with it destroys
    it, and so does its expiry."""
    import ce_hermes_paths as hp
    repo = state_settings()['state_repo']
    folder = root_dir(transport_dir())
    if destroy_transport():
        echo('Destroyed the earlier transport key.')
    keygen, env = program('age-keygen'), tool_env()
    p = subprocess.run(hp.classic_age_keygen(keygen, env=env), stdin=subprocess.DEVNULL, capture_output=True, text=True,
                       env=env, timeout=60)
    if p.returncode:
        raise Refused('age-keygen failed; nothing was kept.')
    path = folder / 'transport.key'
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(p.stdout)
    p = None
    q = subprocess.run([keygen, '-y', str(path)], stdin=subprocess.DEVNULL, capture_output=True,
                       text=True, env=env, timeout=60)
    recipient = q.stdout.strip()
    if q.returncode or not hp.AGE_RECIPIENT.fullmatch(recipient):
        destroy_transport()
        raise Refused('age-keygen did not give a usable recipient; nothing was kept.')
    tmp = folder / '.transport.json.new'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(json.dumps({'schema': 1, 'recipient': recipient, 'created': int(time.time())}) + '\n')
    os.replace(tmp, folder / 'transport.json')
    echo('Prepared a transport key for one Password Manager import (root-only in ' + str(folder) + ', valid '
         + str(TRANSPORT_TTL // 3600) + ' h). Its recipient:\n\n  ' + recipient + '\n\n'
         'On your workstation, with your recovery identity, for the newest backup on ' + BRANCH + ' (add -Payload NAME for another):\n'
         '  pwsh -NoProfile -File .\\machines\\windows\\Export-BrowserRestore.ps1 -Store password-manager -Recipient ' + recipient
         + ' -Identity <your recovery identity file> -Out <new file>'
         + hp.restore_repository_option(repo) + 'It prints a SHA-256; copy <new file> here, then:\n'
         '  ' + RESTORE + ' --import <file> --target scratch')
    return 0


def transport() -> dict:
    """The prepared transport key, or a refusal that says how to make one. An expired or unreadable key is destroyed,
    never used."""
    return preserve_read_transport(
        transport_dir(), read_bytes=read_small, destroy=destroy_transport,
        prepare_cmd=PREPARE, action_phrase='re-encrypt the backup', again_phrase='re-encrypt',
        ttl=TRANSPORT_TTL, refused_cls=Refused,
    )


# ---------- restore: decrypt and verify, in memory ----------

def manifest_problem(m) -> str | None:
    """Why a manifest is not one this release reads, or None."""
    if not isinstance(m, dict) or m.get('kind') != KIND:
        return 'not a Password Manager backup manifest'
    if m.get('schema') != 1:
        return 'schema ' + str(m.get('schema')) + ' (this release reads 1; update OS)'
    if not isinstance(m.get('store_id'), str) or not pms.UUID4.fullmatch(m['store_id']):
        return 'no store id'
    if type(m.get('generation')) is not int or m['generation'] < 1 or not isinstance(m.get('created_at'), str):
        return 'no generation or creation time'
    members = m.get('members')
    if (not isinstance(members, list) or [x.get('name') if isinstance(x, dict) else None for x in members] != list(MEMBERS)
            or not all(isinstance(x.get('sha256'), str) and HEX64.fullmatch(x['sha256']) and type(x.get('size')) is int
                       and 0 < x['size'] <= pms.MAX_STORE for x in members)):
        return 'members are not the store document with its SHA-256 and size'
    return None


def decrypt(src_fd: int, identity: pathlib.Path, progress: dict) -> dict:
    """Decrypt an import into memory: manifest.json first, then exactly the members it names, each bounded by its
    size; nothing is written anywhere. progress['decrypted'] turns true once the transport key has decrypted an
    archive. The digest is of exactly the bytes decrypted."""
    hasher, size = hashlib.sha256(), [0]
    age = subprocess.Popen([program('age'), '--decrypt', '--identity', str(identity)], stdin=subprocess.PIPE,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=tool_env())
    zstd = subprocess.Popen([program('zstd'), '-q', '-d', '-c'], stdin=age.stdout, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env=tool_env())
    age.stdout.close()

    def pump():
        # The file into age, hashed on the way: what the owner compares is what was decrypted.
        with contextlib.suppress(OSError, ValueError):
            for chunk in iter(lambda: os.read(src_fd, 1 << 20), b''):
                hasher.update(chunk)
                size[0] += len(chunk)
                age.stdin.write(chunk)
        with contextlib.suppress(OSError, ValueError):
            age.stdin.close()
    feeder = threading.Thread(target=pump, daemon=True)
    feeder.start()
    out = {'manifest': None, 'members': {}}
    failure = None
    try:
        with tarfile.open(fileobj=zstd.stdout, mode='r|') as tar:
            progress['decrypted'] = True
            for info in tar:
                _read_member(tar, info, out)
        if out['manifest'] is None:
            raise Refused('The archive is empty: it is not a Password Manager backup. Nothing was restored.')
        missing = [n for n in MEMBERS if n not in out['members']]
        if missing:
            raise Refused('The archive lacks ' + ', '.join(missing) + ': it is not a whole Password Manager backup. '
                          'Nothing was restored.')
    except BaseException as e:
        failure = e
        for proc in (zstd, age):
            with contextlib.suppress(OSError):
                proc.kill()
    finally:
        feeder.join(30)
        zrc, arc = zstd.wait(), age.wait()
        zerr, aerr = zstd.stderr.read().decode(errors='replace'), age.stderr.read().decode(errors='replace')
        for pipe in (zstd.stdout, zstd.stderr, age.stderr):
            pipe.close()
    if isinstance(failure, (Refused, KeyboardInterrupt)):
        out = None
        raise failure
    if arc:
        out = None
        if 'no identity matched' in aerr:
            raise Refused('The file was not encrypted to this machine\'s transport key: re-encrypt it on your workstation to the '
                          'recipient ' + PREPARE + ' printed. Nothing was restored.') from None
        raise Refused('age could not decrypt the file with the transport key (' + aerr.strip()[-200:] + '): it is not '
                      'a whole re-encrypted backup. Nothing was restored.') from None
    if failure is not None or zrc:
        out = None
        why = 'zstd: ' + zerr.strip()[-200:] if zrc else type(failure).__name__
        raise Refused('The archive is malformed (' + why + '): it is not a Password Manager backup. Nothing was '
                      'restored.') from None
    out['sha256'], out['size'] = hasher.hexdigest(), size[0]
    return out


def _read_member(tar, info, out):
    if out['manifest'] is None:
        if info.name != MANIFEST or not info.isreg() or info.size > MANIFEST_LIMIT:
            raise Refused('The archive does not begin with ' + MANIFEST + ': it is not a Password Manager backup. '
                          'Nothing was restored.')
        try:
            manifest = json.loads(tar.extractfile(info).read())
        except ValueError:
            raise Refused(MANIFEST + ' is not JSON: the archive is malformed. Nothing was restored.') from None
        why = manifest_problem(manifest)
        if why:
            raise Refused('The archive\'s ' + MANIFEST + ' is not one this release reads (' + why + '). Nothing was '
                          'restored.')
        out['manifest'] = manifest
        return
    expected = {x['name']: x['size'] for x in out['manifest']['members']}
    if info.name not in expected or info.name in out['members'] or not info.isreg():
        raise Refused('The archive holds ' + repr(info.name[:80]) + ', which its manifest does not name once as a '
                      'file: it is malformed. Nothing was restored.')
    if info.size != expected[info.name]:
        raise Refused('The archive\'s ' + info.name + ' is not the size its manifest names: it is malformed. Nothing '
                      'was restored.')
    out['members'][info.name] = tar.extractfile(info).read(info.size + 1)


def verify(unpacked, live, live_raw) -> list:
    """[(level, check, detail)] of what the import proves, in memory, before anything is placed."""
    m, rows = unpacked['manifest'], []
    raw = unpacked['members'][MEMBER]
    member = m['members'][0]
    same = len(raw) == member['size'] and hmac.compare_digest(hashlib.sha256(raw).hexdigest(), member['sha256'])
    rows.append(('PASS' if same else 'FAIL', 'members', MEMBER + ' is exactly what the manifest names (SHA-256 and '
                 'size)' if same else MEMBER + ' differs from the SHA-256 or size its manifest names'))
    try:
        document = pms.decode(raw)
    except s.Coded as e:
        rows.append(('FAIL', 'integrity', 'the store fails its own integrity check (' + e.code + ')'))
        return rows
    rows.append(('PASS', 'integrity', 'the store passes its own integrity check (format, digest, schema '
                 + str(document['schema_version']) + ', every field)'))
    identity = (document['store_id'], document['generation']) == (m['store_id'], m['generation'])
    rows.append(('PASS' if identity else 'FAIL', 'identity', 'store ' + m['store_id'][:8] + '..., generation '
                 + str(m['generation']) + (', as the manifest names' if identity else ': the manifest names another')))
    document = None
    state = live.get('state')
    if state != 'ok':
        rows.append(('INFO', 'live', 'the live store is ' + str(state) + ': nothing to compare with'))
    elif live['store_id'] != m['store_id']:
        rows.append(('WARN', 'live', 'the live store is another store (id ' + live['store_id'][:8] + '..., generation '
                     + str(live['generation']) + '): a live import replaces it'))
    elif live['generation'] == m['generation']:
        identical = live_raw is not None and hmac.compare_digest(hashlib.sha256(live_raw).digest(),
                                                                 hashlib.sha256(raw).digest())
        rows.append(('PASS' if identical else 'WARN', 'live',
                     'identical to the live store at generation ' + str(m['generation']) if identical else
                     'differs from the live store at the same generation ' + str(m['generation'])
                     + ' (generations restart after an earlier restore)'))
    elif live['generation'] > m['generation']:
        ahead = live['generation'] - m['generation']
        rows.append(('WARN', 'live', 'the live store is ' + str(ahead) + ' change' + ('' if ahead == 1 else 's')
                     + ' ahead (generation ' + str(live['generation']) + '): a live import takes them out of the live '
                     'store (kept in its rollback copy) and asks ' + CONFIRM))
    else:
        rows.append(('INFO', 'live', 'the live store is at generation ' + str(live['generation']) + ', older than this '
                     'backup'))
    return rows


def read_live_raw(st) -> bytes | None:
    """The live store file's bytes as they are (valid or not), for comparison and the rollback copy; None when there
    is none. Refused when it is not a private regular file or larger than any store."""
    try:
        fd = os.open(st.folder / MEMBER, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise Refused(str(st.folder / MEMBER) + ' cannot be read (' + (e.strerror or type(e).__name__) + '); nothing '
                      'was changed.') from None
    with os.fdopen(fd, 'rb') as f:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise Refused(str(st.folder / MEMBER) + ' is not a regular file of this account; nothing was changed.')
        raw = f.read(pms.MAX_STORE + 1)
    if len(raw) > pms.MAX_STORE:
        raise Refused(str(st.folder / MEMBER) + ' is larger than any store; inspect it. Nothing was changed.')
    return raw


def open_import(path) -> int:
    return preserve_open_import(path, refused_cls=Refused)


def ask_word(message):
    """The owner types CONFIRM at a terminal: never pre-authorized on a command line and never read from a pipe."""
    if not sys.stdin.isatty():
        raise Refused(message + '\nTyping ' + CONFIRM + ' at a terminal is required; nothing was changed.')
    echo(message)
    if input('Type ' + CONFIRM + ' to continue: ') != CONFIRM:
        raise Refused('Cancelled: the confirmation did not match. Nothing was changed.')


def restore_import(path, target, do_apply) -> int:
    """`backup restore --import FILE --target scratch|live`. Every target decrypts into memory and verifies; a preview
    keeps the transport key. `scratch apply` records the verdict; `live apply` replaces the live store. Once an apply
    has decrypted with the transport key, the key is destroyed, whatever follows."""
    if target not in ('scratch', 'live'):
        raise Refused('--target is scratch (verify in memory) or live (replaces the live store).')
    repo = state_settings()['state_repo']
    key = transport()
    src = open_import(path)
    progress = {}
    unpacked = live_raw = None
    try:
        unpacked = decrypt(src, key['path'], progress)
        m = unpacked['manifest']
        st = store()
        live = live_facts(st)
        live_raw = read_live_raw(st) if live['state'] == 'ok' else None
        checks = verify(unpacked, live, live_raw)
        live_raw = None
        echo('PASSWORD MANAGER IMPORT ' + ('' if do_apply else 'PREVIEW ') + ('(verified in memory only)'
             if target == 'scratch' else 'into the LIVE store'))
        echo('  Import SHA-256       ' + unpacked['sha256'] + ' (compare with what Export-BrowserRestore.ps1 printed)')
        echo('  Backup               taken ' + m['created_at'] + ' on ' + str(m.get('host')) + ' by OS '
             + str(m.get('ce_version')) + '; generation ' + str(m['generation']) + ', '
             + str(sum(m['accounts'].values()) if isinstance(m.get('accounts'), dict) else '?') + ' accounts')
        for level, check, detail in checks:
            echo('  ' + {'PASS': '✓', 'FAIL': '✕', 'WARN': '!', 'INFO': 'i'}[level] + ' ' + check.ljust(18) + ' '
                 + detail)
        bad = [check for level, check, _ in checks if level == 'FAIL']
        if bad:
            if do_apply:
                with contextlib.suppress(OSError, Refused):
                    record({'kind': 'import', 'target': target, 'result': 'failed', 'checks': bad,
                            'sha256': unpacked['sha256']})
            raise Refused('The import did not verify (' + ', '.join(bad) + '); nothing was restored.')
        verdict = next(detail for level, check, detail in checks if check == 'live')
        identical = verdict.startswith('identical')
        problem = live_problem(live) if target == 'live' else None
        if not do_apply:
            if problem:
                echo('  ! Before applying: ' + problem)
            elif target == 'live':
                echo('\n' + ('Applying changes nothing: the live store is this backup.' if identical else
                             'Applying asks ' + CONFIRM + ', then, under the broker\'s write lock, copies the live store '
                             'to ' + str(rollback_root()) + '/<time> (never deleted) and replaces it with this backup.'))
            echo('\nNo changes made. The transport key stays until an import apply uses it or it expires. Apply with: '
                 + RESTORE + ' --import ' + str(path) + ' --target ' + target + ' apply')
            return 0
        if target == 'scratch':
            record({'kind': 'import', 'target': 'scratch', 'result': 'verified', 'sha256': unpacked['sha256'],
                    'generation': m['generation'], 'created_at': m['created_at'], 'live': verdict[:120]})
            echo('✓ The import verifies: it is the backup of ' + m['created_at'] + ' at generation '
                 + str(m['generation']) + ', exact to its manifest' + ('; identical to the live store' if identical
                                                                          else '') + '. Nothing was written: the '
                 'decrypted store stayed in memory. To replace the live store: ' + PREPARE + ', re-encrypt on your workstation '
                 'again, then ' + RESTORE + ' --import FILE --target live apply')
            return 0
        if problem:
            raise Refused('The live store cannot be replaced now: ' + problem + '. Nothing was restored.')
        if identical:
            record({'kind': 'restore', 'result': 'identical', 'sha256': unpacked['sha256'], 'generation': m['generation']})
            echo('The live store is identical to this backup at generation ' + str(m['generation']) + '; nothing was '
                 'changed.')
            return 0
        ahead = live.get('state') == 'ok' and live['store_id'] == m['store_id'] and live['generation'] > m['generation']
        ask_word('Replace the Password Manager store (' + (
            'generation ' + str(live['generation']) if live.get('state') == 'ok' else 'now ' + live['state'])
            + ') with the backup of ' + m['created_at'] + ' (generation ' + str(m['generation']) + ', import '
            + unpacked['sha256'][:12] + '...)?'
            + (' The live store is ' + str(live['generation'] - m['generation']) + ' changes AHEAD of this backup: they '
               'leave the live store.' if ahead else '')
            + ' The current store is copied to ' + str(rollback_root()) + ', never deleted.')
        return place_live(unpacked, live, repo)
    finally:
        os.close(src)
        unpacked = live_raw = key = None
        if do_apply and progress.get('decrypted'):
            destroy_transport()
            echo('Destroyed the transport key: a further import needs --import-prepare and a new re-encryption.')


def live_problem(live) -> str | None:
    """Why a live import may not replace the live store; None when it may."""
    if live['state'] == 'store_newer':
        return 'the live store is from a newer OS release; restore it with that release'
    if live['state'] == 'refused':
        return ('the live store or its folder is not private to root (' + str(store().folder) + '); inspect it, a '
                'restore never writes through it')
    return None


def same_live(a, b) -> bool:
    keys = ('state', 'store_id', 'generation')
    return all(a.get(k) == b.get(k) for k in keys)


def place_live(unpacked, shown, repo) -> int:
    """The verified store in place of the live one, under the broker's write lock. The live store as it is (also when
    it fails its check) is copied first into a dated rollback folder; the restored document replaces it atomically
    (temporary file, fsync, rename, fsync of the folder) and is read back; a failure after the replace puts the
    previous one back."""
    m = unpacked['manifest']
    raw = unpacked['members'][MEMBER]
    st = store()
    stamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
    rollback = None
    try:
        with st.locked():
            now = live_facts(st)
            if not same_live(now, shown):
                raise Refused('The live store changed while you confirmed (it is now ' + (
                    'generation ' + str(now['generation']) if now.get('state') == 'ok' else str(now['state']))
                    + '); nothing was restored. Run the import again.')
            if live_problem(now):
                raise Refused('The live store cannot be replaced now: ' + live_problem(now) + '. Nothing was restored.')
            facts = published(repo, m)
            folder = store_folder(st, create=True)
            previous = read_live_raw(st)
            if previous is not None:
                rollback = keep_rollback(previous, stamp)
            replace_store(folder, raw)
            try:
                placed = st.raw()
                if not hmac.compare_digest(hashlib.sha256(placed).digest(), hashlib.sha256(raw).digest()):
                    raise ValueError('read back differs')
                pms.decode(placed)
                placed = None
            except (OSError, ValueError, s.Refusal) as e:
                if previous is not None:
                    replace_store(folder, previous)
                raise ValueError('The restored store did not read back as written (' + type(e).__name__ + '); the '
                                 'previous store was put back' + (' and is also kept in ' + str(rollback)
                                                                  if rollback else '') + '.') from None
            previous = None
            try:
                write_backed_up(st, m['store_id'], m['generation'], facts.get('commit'), facts.get('sha256'), repo=repo)
            except (OSError, Refused) as e:
                # Clear the old receipt before another writer can install a new one.
                with contextlib.suppress(OSError):
                    os.unlink(st.folder / pms.BACKUP)
                echo('! ' + str(st.folder / pms.BACKUP) + ' could not be written (' + type(e).__name__
                     + '): status counts this store as never backed up until the next ' + COMMAND + ' apply.')
    except s.Coded as e:
        raise Refused('The broker\'s write lock or state folder refused the restore (' + e.code + '); nothing was '
                      'restored.') from None
    except Refused:
        raise
    except BaseException as e:
        with contextlib.suppress(OSError, Refused):
            record({'kind': 'restore', 'result': 'failed', 'reason': type(e).__name__,
                    'rollback': str(rollback) if rollback else None})
        raise
    for partition in pms.PARTITIONS:
        st.audit({'at': utc(), 'principal': None, 'mode': 'backup', 'op': 'pm.backup', 'action': 'restore',
                  'partition': partition, 'outcome': 'ok'}, stream='changes')
    record({'kind': 'restore', 'result': 'restored', 'sha256': unpacked['sha256'], 'generation': m['generation'],
            'created_at': m['created_at'], 'rollback': str(rollback) if rollback else None,
            'replaced': {k: shown.get(k) for k in ('state', 'generation')}})
    echo('✓ Restored the Password Manager store from the backup of ' + m['created_at'] + ' (generation '
         + str(m['generation']) + '); it reads back exactly. '
         + ('The previous store is kept in ' + str(rollback) + '; nothing was deleted.' if rollback else
            'There was no previous store to keep.'))
    echo('Logins, fill and get use it at once. Synced accounts are compared with Infisical at their next sync (omctl '
         'secrets sync now NAME); ' + COMMAND + ' counts changes from generation ' + str(m['generation']) + '.')
    return 0


def published(repo, manifest) -> dict:
    """The published commit for these exact bytes. A restore can reuse a generation number."""
    out = {}
    verified = {row.get('commit') for row in rows() if row.get('kind') == 'backup' and row.get('result') == 'published'
                and row.get('repo') == repo and row.get('branch') == BRANCH}
    for row in rows():
        if (row.get('kind') == 'commit' and row.get('repo') == repo and row.get('branch') == BRANCH
                and row.get('commit') in verified and row.get('store_id') == manifest['store_id']
                and row.get('generation') == manifest['generation']
                and row.get('store_sha256') == manifest['members'][0]['sha256']):
            out = {'commit': row['commit'], 'sha256': row.get('sha256')}
    return out


def keep_rollback(previous: bytes, stamp: str) -> pathlib.Path:
    """STATE/restore-rollback/<time>/store.json: the live store's bytes, root-only (0700 folder, 0600 file), synced."""
    root = root_dir(rollback_root())
    name, n = stamp, 1
    while os.path.lexists(root / name):
        n += 1
        name = stamp + '-' + str(n)
    os.mkdir(root / name, 0o700)
    fd = os.open(root / name / MEMBER, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, 'wb') as f:
        f.write(previous)
        f.flush()
        os.fsync(f.fileno())
    sync_dir(root / name)
    sync_dir(root)
    return root / name


def replace_store(folder: pathlib.Path, data: bytes):
    """store.json replaced atomically, the way ce_pm_store writes it: a temporary file in the same folder (a name the
    store clears when interrupted), fsync, rename, fsync of the folder; the initialized marker once a store exists."""
    temporary = folder / ('.store.' + uuid.uuid4().hex + '.tmp')
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            view = None
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary, folder / MEMBER)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise
    sync_dir(folder)
    if not (folder / pms.MARKER).exists():
        marker = os.open(folder / pms.MARKER, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            os.fsync(marker)
        finally:
            os.close(marker)
        sync_dir(folder)


# ---------- status ----------

def restore_rollbacks() -> list:
    with contextlib.suppress(OSError):
        return sorted(str(p) for p in rollback_root().iterdir() if p.is_dir() and not p.is_symlink())
    return []


def status() -> dict:
    """For the CLI's status of the Password Manager (root only): the lane's last backup row, what backup.json names,
    the changes since, whether a transport key waits, and the rollback copies live imports kept. Never a value."""
    if not is_root():
        return {'last_backup': 'not-inspectable', 'backed_up': 'not-inspectable', 'pending_changes': None,
                'transport_key': 'not-inspectable', 'restore_rollbacks': 'not-inspectable'}
    st = store()
    repo = None
    with contextlib.suppress(Refused):
        repo = state_settings()['state_repo']
    backed, warning = destination_receipt(st, repo)
    facts = live_facts(st)
    out = {'branch': BRANCH, 'last_backup': last_backup(repo),
           'backed_up': {k: backed[k] for k in ('generation', 'at', 'commit')} if backed and not warning else None,
           'generation': facts.get('generation'), 'pending_changes': pending_changes(facts, backed),
           'restore_rollbacks': restore_rollbacks()}
    if warning:
        out['backup_warning'] = warning
    try:
        out['transport_key'] = 'prepared' if (transport_dir() / 'transport.json').exists() else 'none'
    except OSError:
        out['transport_key'] = 'unknown'
    return out


# ---------- entry ----------

def restore_parser():
    ap = argparse.ArgumentParser(prog='omctl secrets backup restore', description='Restore the Password Manager '
                                 'store from an encrypted backup.')
    ap.add_argument('--payload', metavar='NAME')
    ap.add_argument('--import-prepare', action='store_true', dest='import_prepare')
    ap.add_argument('--import', dest='import_file', metavar='FILE')
    ap.add_argument('--target', choices=('scratch', 'live'))
    return ap


def main(argv=None) -> int:
    """`backup [apply]` or `backup restore [options] [apply]`: argv as it follows `omctl secrets`."""
    from ce_core import take_apply
    argv, do_apply = take_apply(list(sys.argv[1:] if argv is None else argv))
    if not argv or argv[0] != 'backup':
        raise Refused('Use: ' + COMMAND + ' [apply], or ' + RESTORE + ' [--payload NAME | --import-prepare | --import '
                      'FILE --target scratch|live] [apply].')
    rest = argv[1:]
    if rest and rest[0] != 'restore':
        raise Refused(COMMAND + ' takes no arguments (it publishes to ' + BRANCH + ' of the state repository); end it '
                      'with apply to back up, or use ' + RESTORE + '.')
    a = restore_parser().parse_args(rest[1:]) if rest else None
    # Root: the store, the recipient and the transport key are root's alone.
    try:
        require_host(DEV_HOST)
    except ValueError as e:
        raise Refused(str(e)) from None
    if a is None:
        return backup_main(do_apply)
    if a.import_prepare:
        if a.import_file or a.target or a.payload:
            raise Refused('--import-prepare takes no --import, --target or --payload.')
        return import_prepare()
    if a.import_file:
        if a.payload:
            raise Refused('--payload chooses what the workstation step re-encrypts; --import takes its result.')
        if not a.target:
            raise Refused('--import needs --target scratch (verify in memory) or --target live (replaces the live '
                          'store).')
        return restore_import(a.import_file, a.target, do_apply)
    if a.target:
        raise Refused('--target belongs to --import FILE.')
    return repository_restore(a.payload, do_apply)
