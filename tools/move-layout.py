#!/usr/bin/env python3
"""One manual layout transition, launched with python3 -IB from a verified Cut tree."""
import argparse
import contextlib
import datetime
import errno
import fcntl
import fnmatch
import grp
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import time
from zoneinfo import ZoneInfo

TREE = Path(__file__).resolve().parents[1]
BASE = TREE.parent
sys.path.insert(0, str(TREE / 'kit/lib'))
sys.path.insert(1, str(TREE / 'tools'))
import move_agents
import om_admin_store as store
from om_core import boot_id
import om_settings
import om_protected_tree as protected
import om_manage
import om_kit

# Only these legacy roots belong to this release. Never walk arbitrary ce-* siblings.
ROOTS = {
    '/etc': 'dev',
    '/usr/local/lib': 'dev',
    '/opt': 'hermes',
    '/home': 'dev-phone hermes hermes-preserve',
    '/var/cache': 'dev hermes-build',
    '/var/lib': 'browser-tls dev dev-stage-d dev-trust-probe govr govx preview-local secrets-broker telegram',
    '/run': 'admin browser browser-api browser-viewer dev-phone dev-phone-api dev-phone-podman dev-tls '
            'dev-update hermes hermes-boundary-probe hermes-management home-prepare orca-management owner-pts '
            'preview-local secrets telegram workspace',
    '~/.config': 'dev', '~/.cache': 'dev', '~/.local/share': 'dev browser',
    '~/.local/state': 'dev browser gd', '~/Downloads': 'browser',
}
USERS = ('hermes', 'telegram')
GROUPS = (*USERS, 'admin', 'browser', 'browser-auth', 'dev-phone-client')
ACCESS = ('/etc/sudoers.d/10-ce-editor', '/etc/sudoers.d/20-ce-owner',
          '/etc/ssh/sshd_config.d/00-ce-dev.conf', '/etc/ssh/sshd_config.d/00-ce-devbox.conf')
UNITS = Path('/etc/systemd/system')
TMPFILES = Path('/etc/tmpfiles.d')
OLD = Path('/etc/ce-dev')
NEW = Path('/etc/om')
SSH = Path('/etc/ssh/sshd_config')
DATA = Path('/var/lib/om')
BIN = Path('/usr/local/bin/omctl')
LINK = BIN.with_name('ce-dev')
JOURNAL = BASE / 'move.json'
ROLES = Path('/var/lib/ce-dev/admin/roles')
PROC = Path('/proc')
SWEEPS = ('ce-monitor.service', 'ce-om-projection.service', 'ce-om-projection-inputs.service')
OM_SWEEPS = ('om-monitor.service', 'om-projection.service', 'om-projection-inputs.service')
HERMES_BUILD_HOSTS = (
    'github.com', 'objects.githubusercontent.com', 'raw.githubusercontent.com',
    'pypi.org', 'files.pythonhosted.org', 'registry.npmjs.org',
)
LOCK_WAIT = 15.0
HANDLER_WAIT = 100.0  # Per slice check or handler group. Some requests have longer unit limits.
HERMES_INSTALL_UNIT = re.compile(r'om-hermes-(?:build|probe)-[0-9a-f]{12}\.service\Z')
OLD_HERMES_HELPER = re.compile(r'ce-hermes(?:-build|-probe|-snap)-[0-9a-f]{12}\.service\Z')
HERMES_STOP_WAIT = 105.0
KEEP_ENABLED = ('orca-serve.service',)
WRITABLE_MAP = {
    '.local/state/ce-dev/reports': '.local/state/om/reports',
    '.local/state/ce-gd': '.local/state/om-gd',
}
WRITABLE_KEEP = ('.local/state/ce-devbox/reports',)
RELEASE_STATE = (
    '/var/lib/ce-dev/release-update-status.json', '/var/lib/ce-dev/release-sweep-ready.json',
    '/var/lib/ce-dev/release-lane.json', '/var/lib/ce-dev/machine-update-status.json',
    '/var/lib/ce-dev/pending-toolchain-release.json', '/var/lib/ce-dev/toolchain-lock.json',
)
ENV = {'PATH': '/usr/bin:/usr/sbin', 'LANG': 'C.UTF-8', 'HOME': '/root'}


def run(*args, read=False, check=True, status=False, timeout=None):
    if status:
        return subprocess.run(args, env=ENV, cwd='/', check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
    return subprocess.run(args, env=ENV, cwd='/', check=check, text=True, timeout=timeout,
                          stdout=subprocess.PIPE if read else None).stdout

def require(condition, message):
    if not condition:
        raise ValueError(message)

def mapped(name):
    if name == 'ce-dev':
        return 'om'
    if name == 'ce-dev-stage-d':
        return 'om-hold'
    return re.sub(r'^ce-(?:dev-|om-)?', 'om-', name)

def paths(home):
    for parent, names in ROOTS.items():
        folder = Path(parent.replace('~', home))
        for suffix in names.split():
            name = 'ce-' + suffix
            yield folder / name, folder / mapped(name)
    yield Path('/home/.ce-browser-downloads'), Path('/home/.om-browser-downloads')


def exists(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True

def _is_run_path(path):
    return str(path).startswith('/run/')

def _same_entry(entry_id, dev, ino, parent_dev, boot_changed):
    return entry_id is not None and entry_id == ((parent_dev, ino) if boot_changed else (dev, ino))

def _etc_needs_update():
    rc = run('systemd-analyze', 'condition', 'ConditionNeedsUpdate=/etc', status=True)
    if isinstance(rc, int):
        require(rc in (0, 1), f'Cannot check ConditionNeedsUpdate=/etc (exit {rc}).')
        return rc == 0
    return False

def retire_creators(state, undo=False):
    for name, digest in state.get('creators', ({}, {}))[undo].items():
        path = Path(name)
        info, raw = om_manage.read_regular_stable(path, require_single_link=True)
        if info is not None:
            require(om_kit._owned(path, False) and hashlib.sha256(raw).hexdigest() == digest,
                    f'Changed startup definition: {path}')
            mutate(path, info)
        om_manage._sync_parent(path)


def _unlink_stale_sockets(folder, state):
    # Preserve every bound path, even datagrams and sockets not yet listening.
    fd = open_parent(folder / 'entry', state)
    try:
        for name in os.listdir(fd):
            info = os.lstat(name, dir_fd=fd)
            if not stat.S_ISSOCK(info.st_mode):
                continue
            try:
                rows = (PROC / 'net/unix').read_bytes().splitlines()
            except OSError:
                return
            fields = [row.split(None, 7) for row in rows[1:]]
            if not rows or not rows[0].startswith(b'Num') or any(len(row) < 7 for row in fields):
                return
            if not any(len(row) == 8 and row[7] == os.fsencode(folder / name) for row in fields):
                current = os.lstat(name, dir_fd=fd)
                if stat.S_ISSOCK(current.st_mode) and os.path.samestat(info, current):
                    mutate(folder / name, info, fd=fd)
    finally:
        os.close(fd)

def _rmdir_tmpfiles(paths, *, om_sockets=False, state=None):
    for raw in sorted(set(paths), key=lambda s: len(Path(s).parts), reverse=True):
        try:
            folder = Path(raw)
            if stat.S_ISDIR((info := folder.lstat()).st_mode):
                if om_sockets and any(p == 'om' or p.startswith('om-') for p in folder.parts):
                    _unlink_stale_sockets(folder, state)
                mutate(folder, info, state=state)
        except FileNotFoundError:
            pass
        except OSError:
            print(f'Left non-empty tmpfiles directory after reboot: {raw}', file=sys.stderr, flush=True)

def _enable_with_kept(units, kept):
    control('enable', [*units, *kept])
    for u in kept:
        require(run('systemctl', 'show', '-p', 'UnitFileState', '--value', u, read=True).strip() == 'enabled',
                f'Kept unit did not re-enable: {u}')

def check_folder(folder, info, state):
    ids = {(kind, new): number for kind, old, new, number in state.get('accounts', ())}
    uid = state.get('uid') if state.get('home') and folder.is_relative_to(state['home']) else 0
    shared = {}
    for prefix in ('ce', 'om'):
        browser = Path('/run') / (prefix + '-browser')
        if folder == browser / 'runtime':
            uid = state.get('uid')
        shared[browser] = (0, ids.get(('group', 'om-browser')), 0o2770)
        shared[browser / 'X11'] = (0, ids.get(('group', 'om-browser')), 0o1770)
        shared[Path(f'/run/{prefix}-admin/om-refresh')] = (0, state.get('gid'), 0o770)
        if folder.is_relative_to(f'/home/{prefix}-hermes') or folder.is_relative_to(f'/var/cache/{prefix}-hermes-build'):
            uid = ids.get(('user', 'om-hermes'))
        if folder.is_relative_to(f'/var/lib/{prefix}-telegram') or folder == Path(f'/run/{prefix}-telegram'):
            uid = ids.get(('user', 'om-telegram'))
    if str(folder) in ('/home/ce-dev-phone/data', '/home/om-phone/data'):
        rows = (TREE / 'kit/templates/om-phone.tmpfiles').read_text().splitlines()
        _, _, mode, user, group, _ = next(row.split() for row in rows if row.startswith('d /home/om-phone/data '))
        shared[folder] = (int(user), int(group), int(mode, 8))
    valid = info.st_uid in (0, uid) and not info.st_mode & 0o022
    expected = f'root or UID {uid} without group or other write access' if uid else 'root without group or other write access'
    if special := shared.get(folder):
        valid = (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == special
        expected = f'{special[0]}:{special[1]} mode {special[2]:04o}'
    retry = ' Keep the original login open. Restore that directory and repeat --back.' if 'reversing' in state else ''
    require(stat.S_ISDIR(info.st_mode) and valid, f'Unsafe return parent: {folder}, expected {expected}.' + retry)

def open_parent(path, state=None):
    return move_agents.checked_parent(path, lambda folder, info: check_folder(folder, info, state or {}))

def checked_dir(path, state=None):
    os.close(open_parent(path / 'entry', state))


def identity():
    require(os.geteuid() == 0 and sys.flags.isolated and sys.dont_write_bytecode,
            'Use sudo python3 -IB from the checked release.')
    require(BASE == Path('/var/lib/os-move') and TREE.name == 'tree', 'Use the independent protected release folder.')
    checked_dir(TREE)
    binfo = BASE.lstat()
    require(stat.S_ISDIR(binfo.st_mode) and binfo.st_uid == 0 and binfo.st_gid == 0
            and stat.S_IMODE(binfo.st_mode) == 0o700, 'The move directory must be root:root 0700.')
    source = BASE / 'source.json'
    require(om_kit._owned(source, False), 'Unprotected release record.')
    proof = json.loads(source.read_bytes())
    om_kit._require_protected_cut(TREE, proof)
    _, digest = protected.verify_manifest_tree(TREE)
    require(proof.get('manifest_digest') == digest and proof.get('state') == 'verified',
            'Verify the Cut manifest and release identity first.')
    return proof

def save(state, step, outcome):
    checked_dir(BASE)
    state['last'] = [step, outcome]
    om_manage.atomic(JOURNAL, json.dumps(state, sort_keys=True) + '\n', 0o600)
    with (BASE / 'steps.log').open('a') as log:
        print(time.time_ns(), state.get('commit', '-'), step, outcome, file=log, flush=True)
        os.fsync(log.fileno())
    om_manage._sync_parent(JOURNAL)

def once(state, step, action, *, retry_on_issues=False):
    if step in state['done']:
        return
    state.setdefault('attempted', []).append(step)
    save(state, step, 'pending')
    result = action()
    if retry_on_issues and result:
        return result
    state['done'].append(step)
    save(state, step, 'done')


def fingerprint(folder):
    """The relative names and bytes matter. Directory metadata changes on a rename."""
    result = {}
    def failed(exc):
        raise exc
    for root, dirs, files in os.walk(folder, onerror=failed):
        for name in dirs + files:
            path = Path(root) / name
            if path.is_symlink():
                raise ValueError('Unexpected link inside saved records.')
            if path.is_file():
                with path.open('rb') as stream:
                    result[str(path.relative_to(folder))] = hashlib.file_digest(stream, 'sha256').hexdigest()
    return result

def records(home, var, moves=None, boot_changed=False):
    def current(old):
        pair = next((row for row in moves or () if row[0] == str(old)), ())
        if moves is None or (not pair and not exists(old) and not exists(old.with_name(mapped(old.name)))):
            return old
        require(len(pair) == 4, f'Missing saved directory identity: {old}')
        parent_dev = old.parent.stat().st_dev
        for path in (Path(pair[1]), old):
            with contextlib.suppress(FileNotFoundError):
                info = path.lstat()
                if stat.S_ISDIR(info.st_mode) and _same_entry((info.st_dev, info.st_ino), *pair[2:], parent_dev, boot_changed):
                    return path
        raise ValueError(f'Saved directory identity missing at {old} and {pair[1]}')
    tg = current(var.with_name(var.name.split('-')[0] + '-telegram'))
    var = current(var)
    root = var / 'admin'
    result = {}
    for key, path in (('watch.json', root / 'watch.json'), ('owner-requests', root / 'owner-requests'),
                      ('monitor', var / 'monitor'), ('telegram', tg), ('pod', Path(home) / '.local/state/pod')):
        if exists(path):
            require(not path.is_symlink(), 'Saved record root must be real.')
            result[key] = (fingerprint(path) if path.is_dir() else
                           hashlib.sha256(path.read_bytes()).hexdigest())
    return result


def account(kind, name):
    try:
        return pwd.getpwnam(name).pw_uid if kind == 'user' else grp.getgrnam(name).gr_gid
    except KeyError:
        return None

def account_move(kind, old, new, number):
    current, target = account(kind, old), account(kind, new)
    if current is None and target == number:
        return
    require(current == number and target is None, f'Unexpected {kind} identity: {old} or {new}')
    checked_dir(Path('/etc'))
    if kind == 'group':
        run('groupmod', '-n', new, old)
    else:
        args = ['-d', '/home/' + new] if pwd.getpwnam(old).pw_dir == '/home/' + old else []
        run('usermod', '-l', new, *args, old)
    require(account(kind, new) == number and account(kind, old) is None, 'Numeric identity changed.')


def mutate(path, info, dest=None, *, replace=False, root=None, fd=None, state=None):
    """All removals and renames use the checked entry and the same pinned parent."""
    with contextlib.ExitStack() as stack:
        if fd is None:
            fd = open_parent(path, state)
            stack.callback(os.close, fd)
        if root:
            base, identity = root
            ancestor = os.stat('/'.join(['..'] * len(path.parent.relative_to(base).parts)) or '.', dir_fd=fd)
            require(os.path.samestat(identity, ancestor), f'Changed parent of {path}')
        require(os.path.samestat(info, os.lstat(path.name, dir_fd=fd)), f'Changed entry: {path}')
        if dest is None:
            (os.rmdir if stat.S_ISDIR(info.st_mode) else os.unlink)(path.name, dir_fd=fd)
        elif replace:
            os.replace(path.name, dest.name, src_dir_fd=fd, dst_dir_fd=fd)
        else:
            require(dest.parent in path.parents, f'Unexpected parking directory: {dest}')
            om_manage._renameat2(fd, path.name, os.path.relpath(dest, path.parent), om_manage._RENAME_NOREPLACE)
            if dest.parent != path.parent:
                om_manage._sync_parent(dest)
        os.fsync(fd)

def move_aside(path, target_name, aside=None, *, state=None, final_parent=None, fd=None, info=None, folder=None):
    dest = (folder or path.parent) / target_name
    info = info or path.lstat()
    if aside is not None:
        prior = next((r for r in aside if r[0] == str(path) and not exists(Path(r[1]))), None)
        if prior:
            dest = Path(prior[1])
            final_parent = Path(prior[2]).parent if len(prior) > 2 else final_parent
        else:
            if not final_parent and state and not folder:
                final_parent = next((str(Path(a) / path.parent.relative_to(b)) for a, b, *_ in state.get('moves', ())
                                     if path.parent.is_relative_to(b)), None)
            aside.append([str(path), str(dest)] + ([str(Path(final_parent) / dest.name)] if final_parent else []))
        if state is not None:
            state.setdefault('aside_sources', {})[str(dest)] = [info.st_dev, info.st_ino]
            save(state, 'aside', f'{path} -> {dest}')
    mutate(path, info, dest, fd=fd, state=state)
    label = 'Moved recreated path aside' if fd is not None else 'Moved path aside'
    print(f'{label}: {path} -> {dest}' + (f' (finally {Path(final_parent) / dest.name})' if final_parent else ''),
          file=sys.stderr, flush=True)
    return dest

def rename(old, new, dev, ino, *, aside=None, state=None, final_parent=None, boot_changed=False, inspect_only=False):
    """Only the original inode at the destination proves a completed rename."""
    require(old.parent == new.parent, 'Move must stay in the same directory.')
    fd = open_parent(old, state)
    try:
        parent_dev = os.fstat(fd).st_dev
        def entry(path):
            with contextlib.suppress(FileNotFoundError):
                return os.lstat(path.name, dir_fd=fd)
        def original(st):
            return st and _same_entry((st.st_dev, st.st_ino), dev, ino, parent_dev, boot_changed)
        a, b = entry(old), entry(new)
        if (a is None or inspect_only or aside is not None) and original(b):
            if not inspect_only:
                os.fsync(fd)
                if a:
                    print(f'Original already at {new}. Left unrelated path untouched: {old}', file=sys.stderr, flush=True)
            return
        require(original(a), f'Unexpected source (missing or inode changed): {old} -> {new}')
        if inspect_only:
            return
        if b is not None:
            require(aside is not None, f'Occupied target: {new} (moving {old})')
            move_aside(new, f'.os-back-aside-{new.name}-{time.time_ns()}', aside,
                       state=state, final_parent=final_parent, fd=fd, info=b)
        mutate(old, a, new, fd=fd)
    finally:
        os.close(fd)


def hold():
    import om_hold
    om_hold.assert_no_hold('layout move')
    old = Path('/var/lib/ce-dev-stage-d')
    if exists(old):
        checked_dir(old)
        require(not exists(old / 'hold'), 'Release blocked by the existing maintenance hold.')


def shipped_unit_pairs():
    # Derive names from the shipped unit inventory, never a wildcard over installed units.
    templates = TREE / 'kit/templates'
    names = {p.name for p in templates.iterdir() if p.name.startswith('om-') and p.suffix in
             ('.service', '.socket', '.timer', '.path', '.slice')}
    names.update(('om-workloads.slice', 'om-hermes.slice', 'om.slice'))
    for name in sorted(names):
        if name == 'om.slice':
            old = 'ce.slice'
        elif name.startswith('om-phone.'):
            old = 'ce-dev-' + name[3:]
        elif name.startswith(('om-comms.', 'om-projection')):
            old = 'ce-' + name
        else:
            old = 'ce-' + name[3:]
        yield old, name

def unit_pairs(home):
    yield from shipped_unit_pairs()
    path = Path(home) / 'Downloads/ce-browser'
    if exists(path):
        yield tuple(run('systemd-escape', '--path', '--suffix=mount', str(p), read=True).strip()
                    for p in (path, path.with_name('om-browser')))


def _lstat_opt(path, errors, label):
    try:
        return Path(path).lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        errors.append(f'Unreadable {label} {path}: {type(exc).__name__}')

def _dir_items(path, errors, label, pattern=None):
    info = _lstat_opt(path, errors, label)
    if info is None:
        return []
    if stat.S_ISLNK(info.st_mode):
        errors.append(f'{path} is a link, not checked')
    elif not stat.S_ISDIR(info.st_mode):
        errors.append(f'Not a directory: {path}')
    else:
        try:
            return sorted(p for p in path.iterdir() if pattern is None or fnmatch.fnmatchcase(p.name, pattern))
        except OSError as exc:
            errors.append(f'Unreadable {label} {path}: {type(exc).__name__}')
    return []

def listing(path, pattern):
    errors = []
    result = _dir_items(path, errors, 'directory', pattern)
    require(not errors, '\n'.join(errors))
    return result


def check_stored_formats(home, *, var=Path('/var/lib/ce-dev'), pm_dir=Path('/var/lib/ce-secrets-broker/pm'),
                         tg_dir=Path('/var/lib/ce-telegram'), hermes_home=Path('/home/ce-hermes')):
    """Read-only check: list discovered stored format names (never values) and stop on unknown/missing/unreadable."""
    import om_browser_preserve, om_decisions, om_hermes_state, om_orca_resume, om_pm_store, om_start_ready, om_telegram_relay
    errors, seen = [], []
    def load_json(path):
        try:
            if isinstance(doc := json.loads(path.read_bytes()), dict):
                return doc
            errors.append(f'Stored record is not a JSON object: {path}')
        except (OSError, ValueError) as exc:
            errors.append(f'Unreadable stored record {path}: {type(exc).__name__}')

    def check_field(path, key, expected):
        if _lstat_opt(path, errors, 'stored record') is None or (doc := load_json(path)) is None:
            return
        if not isinstance(val := doc.get(key), str) or not val:
            errors.append(f'Missing {key} in stored record {path}')
        elif val != expected:
            errors.append(f'Unknown {key} {val!r} in {path} (expected {expected!r})')
        else:
            seen.append(f'{path.name}:{key}={val}')

    check_field(pm_dir / 'store.json', 'format', om_pm_store.FORMAT)
    check_field(pm_dir / 'backup.json', 'branch', om_pm_store.BACKUP_BRANCH)
    for rec_path, ok_kinds, ok_branch in (
        (var / 'password-manager/preservation.jsonl', {'backup', 'commit', 'import', 'restore'}, om_pm_store.BACKUP_BRANCH),
        (var / 'browser/preservation.jsonl', {'backup', 'commit', 'headroom_notice', 'import', 'restore'}, om_browser_preserve.BRANCH),
    ):
        if _lstat_opt(rec_path, errors, 'stored record') is None:
            continue
        try:
            lines = [ln for ln in rec_path.read_bytes().decode('utf-8').splitlines() if ln.strip()]
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(f'Unreadable stored record {rec_path}: {type(exc).__name__}')
            continue
        for idx, ln in enumerate(lines, 1):
            try:
                row = json.loads(ln)
            except ValueError as exc:
                errors.append(f'Unreadable JSON line {idx} in {rec_path}: {type(exc).__name__}')
                break
            if not isinstance(row, dict):
                errors.append(f'Invalid record line {idx} in {rec_path}')
                break
            kind, branch = row.get('kind'), row.get('branch')
            if not isinstance(kind, str) or not kind:
                errors.append(f'Missing kind on line {idx} in {rec_path}')
                break
            if kind not in ok_kinds:
                errors.append(f'Unknown kind {kind!r} in {rec_path}')
                break
            seen.append(f'{rec_path.name}:kind={kind}')
            if branch is not None:
                if branch != ok_branch:
                    errors.append(f'Unknown branch {branch!r} in {rec_path} (expected {ok_branch!r})')
                    break
                seen.append(f'{rec_path.name}:branch={branch}')
    if _lstat_opt(hermes_home / '.hermes/cron/jobs.json', errors, 'stored record') is not None:
        marker = hermes_home / '.hermes' / om_hermes_state.JOBS_REVIEWED
        n_err = len(errors)
        if _lstat_opt(marker, errors, 'stored record') is not None:
            seen.append(f'hermes:{om_hermes_state.JOBS_REVIEWED}')
        elif len(errors) == n_err:
            errors.append(f'Missing Hermes schedule marker {marker}')
    for wf in _dir_items(var / 'admin/orca-resume', errors, 'stored format dir', 'win-*.json'):
        check_field(wf, 'schema', om_orca_resume.SCHEMA)
    for entry in _dir_items(Path(home) / '.cache/ce-dev/claude-status/.start-ready', errors, 'stored format dir'):
        info = _lstat_opt(entry, errors, 'start-ready entry')
        issues = [entry] if fnmatch.fnmatchcase(entry.name, 'issue-*.json') else []
        if not issues and info and not stat.S_ISREG(info.st_mode):
            issues = _dir_items(entry, errors, 'stored format dir', 'issue-*.json')
        for rec in issues:
            if (info := _lstat_opt(rec, errors, 'issue record')) and stat.S_ISREG(info.st_mode):
                check_field(rec, 'schema', om_start_ready.RECORD_SCHEMA)
            else:
                errors.append(f'Expected a regular issue record: {rec}')
    for rf in _dir_items(var / 'admin/owner-requests', errors, 'stored format dir', '*.json'):
        doc = load_json(rf)
        if doc is not None:
            dec = doc.get('decision') if isinstance(doc.get('decision'), dict) else {}
            proposer = dec.get('proposer') if isinstance(dec.get('proposer'), dict) else {}
            prun = proposer.get('run')
            if isinstance(prun, str) and prun.startswith(('ce-recover:', 'om-recover:')):
                if not om_decisions.RECOVER_RUN.fullmatch(prun):
                    errors.append(f'Unknown recover proposer prefix in {rf}')
                else:
                    seen.append(f'{rf.name}:proposer.run={prun.split(":", 1)[0]}')
    notices = tg_dir / 'notices.json'
    if _lstat_opt(notices, errors, 'stored record') is not None:
        doc = load_json(notices)
        if doc is not None:
            for k in doc:
                if isinstance(k, str) and 'digest:' in k:
                    if not om_telegram_relay.OM_DIGEST_KEY.fullmatch(k):
                        errors.append(f'Unknown digest key prefix in {notices}')
                        break
                    seen.append(f'notices.json:digest={k.split(":", 1)[0]}')
    if seen:
        print('Stored formats verified: ' + ', '.join(sorted(set(seen))), flush=True)
    return errors


def check_open_ops(var=Path('/var/lib/ce-dev'), *, waiting=False):
    """Read-only check: stop before renaming when any admin operation is open, unknown, or unreadable."""
    errors, pending = [], []
    for path in _dir_items(Path(var) / 'admin/ops', errors, 'admin ops dir', 'op-*.json'):
        if not store.OP_ID.fullmatch(path.name[:-len('.json')]):
            continue
        try:
            doc = json.loads(path.read_bytes())
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            errors.append(f'Unreadable admin operation {path.stem}: {type(exc).__name__}')
            continue
        state = doc.get('state') if isinstance(doc, dict) else None
        if not isinstance(state, str) or state not in store.TERMINAL:
            target = pending if state in store.STATES and state != 'unknown' else errors
            target.append(f'Open or unknown admin operation blocks move: {path.stem} (state={state})')
    require(not waiting or not errors, 'Open admin operation blocks move:\n' + '\n'.join(errors))
    return errors + pending


def check_hermes_build_network(*, hermes_opt=Path('/opt/ce-hermes'), timeout=5, total_timeout=15.0):
    """Read-only reachability check of Hermes build hosts via curl HEAD; any HTTP status counts as reachable."""
    if not exists(hermes_opt):
        return []
    deadline, errors = time.monotonic() + total_timeout, []
    for host in HERMES_BUILD_HOSTS:
        left = deadline - time.monotonic()
        if left <= 0:
            errors.append(f'Hermes build host unreachable ({host}): timed out')
            continue
        try:
            res = subprocess.run(
                ['/usr/bin/curl', '-sS', '-I', '--max-time', str(timeout), '-o', '/dev/null',
                 '-w', '%{http_code}', f'https://{host}/'],
                env=ENV, cwd='/', timeout=min(timeout, left), capture_output=True, text=True)
            if res.returncode != 0 or not (res.stdout.strip().isdigit() and int(res.stdout.strip()) >= 100):
                errors.append(f'Hermes build host unreachable ({host}): curl exit {res.returncode}')
        except (subprocess.TimeoutExpired, OSError) as exc:
            errors.append(f'Hermes build host unreachable ({host}): {type(exc).__name__}')
    return errors


SETTINGS_OLD_RE = re.compile(
    r'/(?:usr/local/lib|etc|var/lib|opt|home)/ce-(?:dev(?:box)?|telegram|hermes)\b'
    r'|/usr/local/bin/ce-devctl\b|ce-(?:pod-verifier|browser-mcp)\b'
    r'|\b(?:CE_DEV_OWNER_SESSION|CE_BROWSER_SCOPE|CE_BROWSER_ROLE|CE_CONTEXT|CE_AGENT_UNIT|CE_HERMES_SCOPE)\b'
)
SETTINGS_SKIP_CFG = frozenset({
    'chromium', 'chromium-headless', 'Electron', 'google-chrome-for-testing',
    'mozilla', 'antigravity', 'ce-dev', 'pulse', 'dconf', 'JetBrains',
})
SETTINGS_SKIP_SUB = frozenset({
    'Cache', 'Code Cache', 'GPUCache', 'logs', 'log', 'transcripts', 'history', 'tmp', 'cache',
    '__pycache__', 'sessions', 'projects', 'debug', 'file-history', 'shell-snapshots', 'todos',
    'plans', 'backups', 'telemetry', 'statsig', 'paste-cache', 'image-cache', 'plugins',
    'state', 'runs', 'terminals', 'worktrees', 'node_modules', '.git',
})


def _load_settings_allow(base):
    """Load optional host-local relative-path exceptions from BASE/settings-allow.txt (root:root 0600)."""
    allow_file = Path(base) / 'settings-allow.txt'
    try:
        st = allow_file.lstat()
    except FileNotFoundError:
        return set(), []
    except OSError as exc:
        return set(), [f'Unreadable {allow_file}: {exc}']
    if (not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode) or st.st_nlink != 1
            or st.st_uid != 0 or st.st_gid != 0 or stat.S_IMODE(st.st_mode) != 0o600):
        return set(), [f'Unsafe {allow_file}: must be a root:root 0600 single-link regular file.']
    entries = set()
    try:
        text = allow_file.read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError) as exc:
        return set(), [f'Unreadable {allow_file}: {exc}']
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith('#'):
            continue
        p = Path(line)
        if p.is_absolute() or '..' in p.parts:
            return set(), [f'Invalid relative path in {allow_file}: {line}']
        entries.add(p.as_posix().rstrip('/'))
    return entries, []


def check_settings_paths(home, *, etc=Path('/etc'), base=None):
    """Read-only scan of known settings places for old paths/CE_ envs; prints filenames only."""
    hp = Path(home)
    etc = Path(etc)
    local_allow, errors = _load_settings_allow(BASE if base is None else base)
    rewritten = (*move_agents.FILES, *move_agents.POLICY_FILES, move_agents.POD_CONFIG, *move_agents.NEON_WRAPPERS)
    rewrite = {hp / rel for rel in rewritten}
    candidates = [hp / n for n in ('.bashrc', '.profile', '.bash_profile', '.zshrc', '.gitconfig', '.gitignore', '.claude.json')]
    for d in (hp / '.local/bin', hp / '.npm-global/bin', hp / '.local/state/claude', hp / '.local/state/codex',
              hp / '.gemini/config', hp / '.junie', hp / '.config/environment.d'):
        candidates.extend(_dir_items(d, errors, 'settings dir'))
    cfg = hp / '.config'
    def _walk_err(exc):
        if not isinstance(exc, FileNotFoundError):
            errors.append(f'Unreadable settings path: {exc.filename}')
    for c in _dir_items(cfg, errors, 'settings dir'):
        if c.name in SETTINGS_SKIP_CFG:
            continue
        ci = _lstat_opt(c, errors, 'settings file')
        if ci is None:
            continue
        if stat.S_ISREG(ci.st_mode) or stat.S_ISLNK(ci.st_mode):
            candidates.append(c)
        elif stat.S_ISDIR(ci.st_mode):
            for dp, dns, fns in os.walk(c, onerror=_walk_err):
                rel = os.path.relpath(dp, cfg)
                if rel.startswith('orca'):
                    dns[:] = [d for d in dns if d in ('codex-runtime-home', 'home', 'config', 'mcp')]
                else:
                    dns[:] = [d for d in dns if d not in SETTINGS_SKIP_SUB]
                candidates.extend(Path(dp) / fn for fn in sorted(fns))
    etc_info = _lstat_opt(etc, errors, 'settings dir')
    if etc_info is not None and stat.S_ISDIR(etc_info.st_mode):
        candidates.append(etc / 'environment')
        for sub in ('profile.d', 'environment.d', 'cron.d', 'logrotate.d', 'bash_completion.d'):
            candidates.extend(_dir_items(etc / sub, errors, 'settings dir'))
        for d in _dir_items(etc / 'systemd/system', errors, 'settings dir', '*.d'):
            if not d.name.startswith(('ce-', 'om-')):
                info = _lstat_opt(d, errors, 'settings entry')
                if info and stat.S_ISREG(info.st_mode):
                    candidates.append(d)
                elif info:
                    candidates.extend(_dir_items(d, errors, 'settings dir'))
    checked, used_allow = [], []
    for p in dict.fromkeys(candidates):
        sp = str(p)
        if p == etc / 'profile.d/ce-dev.sh':  # Replaced by the installer.
            continue
        pi = _lstat_opt(p, errors, 'settings file')
        if pi is None:
            continue
        try:
            if stat.S_ISLNK(pi.st_mode):
                hit = bool(SETTINGS_OLD_RE.search(os.readlink(p)))
            elif stat.S_ISREG(pi.st_mode):
                sidecar = re.fullmatch(r'(.+\.(?:sqlite|db))-(?:wal|shm|journal)', p.name)
                name = sidecar[1] if sidecar else p.name
                if pi.st_size > 2_000_000 or name.endswith(('.jsonl', '.log', '.sqlite', '.db', '.wal', '.shm',
                                                           '.png', '.jpg', '.webp', '.pyc', '.bin', '.pak')):
                    continue
                hit = bool(SETTINGS_OLD_RE.search(p.read_bytes().decode('utf-8', 'ignore')))
            else:
                continue
        except FileNotFoundError:
            continue
        except OSError:
            errors.append(f'Unreadable settings file: {sp}')
            continue
        if not hit:
            continue
        checked.append(sp)
        if p in rewrite:
            continue
        rel_home = sp[len(str(hp)) + 1:] if sp.startswith(str(hp) + '/') else None
        if rel_home and (rel_home.endswith('.bak') or '.claude.json.tmp.' in rel_home
                         or (rel_home.startswith('.config/orca/orca-') and rel_home.endswith('.json'))):
            continue
        if rel_home and any(rel_home == entry or rel_home.startswith(entry + '/') for entry in local_allow):
            used_allow.append(rel_home)
            continue
        errors.append(f'Unexpected old path/env in settings file: {sp}')
    if checked:
        print('Settings scan hits (filenames only): ' + ', '.join(sorted(checked)), flush=True)
    if used_allow:
        print('Settings scan local allowlist used: ' + ', '.join(sorted(used_allow)), flush=True)
    return errors


def installer_engine(tree):
    """Only a complete install matching its own manifest and lock may be pruned."""
    import om_machine_update as update
    try:
        _, marker = om_manage.read_regular_stable(tree / '.ce-complete')
        if marker != (tree.name + '\n').encode():
            return False
        _, package = om_manage.read_regular_stable(tree / 'package.json')
        _, lock = om_manage.read_regular_stable(tree / 'package-lock.json')
        return bool(package and lock and update.engine_ident(package.decode(), lock.decode()) == tree.name)
    except (OSError, ValueError):
        return False

def check_staging(home=None):
    import om_hermes_paths as hp, om_hermes_state as hs
    import om_install, om_machine_update as update
    names = []
    if home is not None:
        names.extend(BIN.with_name('.' + name + '.new') for name in om_install.ALIASES)
        names.append(Path('/etc/sudoers.d/.om-sudoers-check'))
        names.extend(base / 'secrets' / name for base in (OLD, NEW) for name in ('.configure.pending', '.catalog.next.json'))
        if inputs := update.browser_engine_inputs(TREE / 'kit'):
            engine = Path(home) / update.ENGINE_TREES.relative_to(update.HOME)
            ident = update.engine_ident(*inputs)
            names.extend((engine / '.current.om-new', engine / ('.stage-' + ident)))
            current, previous = engine / 'current', ''
            if exists(engine.parent):
                uid = update.uidgid()[0]
                if info := return_entry(current, dict(home=home, uid=uid)):
                    require(stat.S_ISLNK(info.st_mode) and info.st_uid == uid, f'Unexpected engine selector: {current}')
                    previous = os.readlink(current)
                    require(re.fullmatch('[0-9a-f]{16}', previous), f'Invalid engine link target: {current}')
                    require(installer_engine(engine / previous), f'Unverified engine selector: {current} -> {engine / previous}')
            complete = installer_engine(engine / ident)
            if not complete:
                names.append(engine / ident)
            if not complete or previous != ident:
                for tree in listing(engine, '[!.]*'):
                    if tree.name in (ident, previous) or tree.is_symlink() or not tree.is_dir():
                        continue
                    if not installer_engine(tree):
                        names.append(tree)
    for base, data in ((Path(HERMES_TREES[0]), Path(HERMES_TREES[1])), (hp.HOME, hp.STATE)):
        root = base / hp.HERMES_HOME.name
        for shim in map(Path, (hs.DIGEST_SHIM, hs.LEGACY_DIGEST_SHIM)):
            names.append(root / shim.parent / ('.' + shim.name + '.om-tmp'))
        names.extend(root / 'skins' / ('.' + skin.name + '.om-new')
                     for skin in (TREE / 'kit/templates/hermes-seed/skins').glob('*.yaml'))
        names.append(data / hp.ENV_DIR.name / ('.' + hp.REFUSED_ENV.name + '.new'))
    for path in names:
        with contextlib.suppress(FileNotFoundError):
            os.lstat(path)
            raise ValueError(f'Occupied installer staging name: {path}')

def check_retirements(*, installed=False):
    import om_core
    import om_install
    candidates = [p for p in listing(UNITS, 'om-*')
                  if p.name.endswith(om_install.STALE_UNIT_SUFFIXES + om_install.STALE_DROPIN_SUFFIXES)]
    if not candidates:
        return
    registry = om_core.LOCAL_REG
    if not installed:
        registry = registry.with_name(registry.name.replace('om-', 'ce-', 1))
    expected = om_install.managed_units('dev', TREE / 'kit/templates', preview_reg=registry)
    for path in candidates:
        require(path.name.removesuffix('.d') in expected, f'Unrelated unit would be retired: {path}')

def managed_json(path, limit=om_manage.MAX_MANAGED_BYTES):
    require(om_kit._owned(path, False), f'Missing or unsafe managed record: {path}')
    _, raw = om_manage.read_regular_stable(path, max_bytes=limit, require_single_link=True)
    try:
        data = store._decode_strict_json((raw or b'').decode())
    except ValueError:
        raise ValueError(f'Corrupt managed record: {path}') from None
    require(isinstance(data, dict), f'Expected a JSON object: {path}')
    return data

def check_download(state, *, stopped=False):
    import om_browser_download_cap as cap
    mount = Path(state['home']) / 'Downloads/ce-browser'
    record = OLD / 'browser-download-cap.json'
    image, *drops = [Path(str(p).replace('om-', 'ce-')) for p in (cap.IMAGE_PATH, *cap.DROPIN_PATHS)]
    marker = image.parent / cap.PRE_MIGRATION.name
    require(not exists(marker), f'Interrupted download migration: {marker}')
    unit = cap.MOUNT_UNIT.replace(r'om\x2dbrowser', r'ce\x2dbrowser')
    if unit not in dict(state.get('units', ())) and not any(map(exists, (mount, record, *drops))):
        return
    checked_dir(record.parent)
    data = managed_json(record, cap._MAX_STATE_BYTES)
    ts = data.pop('activated_at_unix', None)
    require(type(ts) in (int, float) and 0 < ts <= sys.float_info.max and type(data.get('schema')) is int
            and type(data.get('limit_bytes')) is int and data == dict(schema=1, state='active',
            kind=mount.name + '-download-cap', limit_bytes=cap.LIMIT_BYTES, mountpoint=str(mount),
            image_path=str(image), mount_unit=unit), f'Inconsistent download activation: {record}')
    for drop in drops:
        require(om_kit._owned(drop, False), f'Missing or unsafe download requirement: {drop}')
        status, detail, _ = cap._inspect_dropins((drop,), state_present=True,
                                expected_text=cap.dropin_text(mountpoint=mount, mount_unit=unit))
        require(status == 'ok', f'{drop}: {detail}')
    require((stopped or os.path.ismount(mount)) and state.get('download_mount') == [str(mount), str(cap.MOUNTPOINT)],
            f'Missing or changed download mount: {mount}')
    require(dict(state['units']).get(unit) == cap.MOUNT_UNIT and unit in state['active']
            and (stopped or unit_active(unit) == 'active'), f'Expected active download unit: {unit}')

def check_serve():
    """An unnamed viewer can leave a persistent proxy outside the trees we move."""
    import om_browser_viewer as viewer
    try:
        config = viewer.read_serve()
    except (OSError, ValueError, subprocess.SubprocessError, RecursionError):
        raise ValueError('Cannot verify Tailscale Serve settings. Check Serve before moving.') from None
    # Include handlers on earlier ports and inside service or foreground configurations.
    pending = [config]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, str) and item.startswith('unix:'):
            path = '/' + item[5:].lstrip('/')
            require(path not in ('/run/ce-browser-api/ui.sock', '/run/ce-browser-api/ui-tls.sock'),
                    f'Tailscale Serve still points to {path}. Disable the old viewer before moving.')

def preflight(proof):
    hold()
    check_orca_processes()
    check_slices(False)
    checked_dir(OLD)
    check_window(OLD)
    settings = om_settings.load(OLD / 'settings.toml', check_machine=True)
    om_settings.check_not_invented(settings)
    home = settings['home']
    state = dict(commit=proof['commit'], home=home, owner=settings['linux_user'], done=[],
                 moves=[], absent_targets=[], accounts=[], access=[], units=[], active=[], enabled=[],
                 keep_enabled=[], edits=[])
    state['boot'] = boot_id()
    state['login_after'] = 0
    errors = []
    def check(ok, reason):
        if not ok:
            errors.append(reason)
    def inspect(action):
        try:
            return action()
        except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as exc:
            errors.append(str(exc))
    inspect(check_serve)
    check(not inspect(_etc_needs_update),
          'Pending /etc update (ConditionNeedsUpdate=/etc): reboot once before renaming so systemd-sysusers will not recreate old accounts after a mid-move reboot.')
    state['original_login'] = inspect(lambda: fresh_login(state))
    inspect(lambda: run(BIN, 'host', 'update', 'integrity'))
    check(run('systemctl', 'show', '-p', 'ActiveState', '--value', 'orca-serve.service',
                read=True).strip() == 'inactive', 'Finish the approved Orca shutdown first.')
    for unit in KEEP_ENABLED:
        if run('systemctl', 'show', '-p', 'UnitFileState', '--value', unit, read=True).strip() == 'enabled':
            state['keep_enabled'].append(unit)
    state['planned_roots'] = {}
    for old, new in paths(home):
        if not _is_run_path(old) and not os.path.ismount(old):
            state['planned_roots'][str(old)] = old.lstat().st_ino if exists(old) else None
        check(not exists(new), f'Target exists: {new}')
        if exists(old):
            check(stat.S_ISDIR(old.lstat().st_mode), f'Expected a real directory: {old}')
            check(old.resolve() == old, f'Unsafe directory: {old}')
            if os.path.ismount(old):
                check(old == Path(home) / 'Downloads/ce-browser', f'Unexpected mount: {old}')
                state['download_mount'] = [str(old), str(new)]
            state['moves'].append([str(old), str(new)])
        else:
            state['absent_targets'].append(str(new))
    for name in ('/var/lib/ce-dev', '/usr/local/lib/ce-dev'):
        check([name, str(Path(name).with_name('om'))] in state['moves'], f'Missing installation: {name}')
    tg_store = Path('/var/lib/ce-telegram')
    check(exists(tg_store) and not tg_store.is_symlink() and tg_store.is_dir(),
          'Missing /var/lib/ce-telegram store.')
    for err in (*check_stored_formats(home), *check_open_ops(), *check_settings_paths(home),
                *check_backup_space(home), *check_hermes_build_network()):
        check(False, err)
    previous = om_kit.installed_release(Path('/usr/local/lib/ce-dev'))
    check(previous['state'] == 'ok' and re.fullmatch(r'0\.6\.\d+', previous['version']) and
            int(previous['version'].split('.')[-1]) >= 632, 'Unrecognized starting release.')
    state['previous'] = previous['source_commit']
    check(not exists(Path('/var/lib/ce-dev/access-transaction/lock')) or
            json.loads(Path('/var/lib/ce-dev/access-transaction/transaction.json').read_bytes())['state'] != 'ARMED',
            'Complete the pending SSH transaction first.')
    # Source promotion replaces the destination directory. Keep the entire previous
    # installed release and Hermes runtime on the original disk for reversal, outside the new trees.
    saved = '/usr/local/lib/.os-before-move'
    saved_hermes = '/opt/.os-before-hermes'
    check(not exists(Path(saved)), 'Previous installed copy already exists.')
    check(not exists(Path(saved_hermes)), 'Previous Hermes copy already exists.')
    for pair in state['moves']:
        if pair[0] == '/usr/local/lib/ce-dev':
            pair[1] = saved
        elif pair[0] == '/opt/ce-hermes':
            pair[1] = saved_hermes
    phone_store = Path('/home/ce-dev-phone/store')
    check(not exists(Path('/home/ce-dev-phone/.os-before-phone-store')), 'Previous phone store copy already exists.')
    if exists(phone_store):
        check(stat.S_ISDIR(phone_store.lstat().st_mode) and phone_store.resolve() == phone_store,
              f'Unsafe directory: {phone_store}')
        state['phone_store'] = [str(phone_store), '/home/om-phone/store', '/home/om-phone/.os-before-phone-store']
    for kind, names in [('group', GROUPS), ('user', USERS)]:
        for suffix in names:
            old = 'ce-' + suffix
            new = mapped(old)
            check(account(kind, new) is None, f'Target {kind} exists: {new}')
            number = account(kind, old)
            if number is not None:
                state['accounts'].append([kind, old, new, number])
    for name in ACCESS:
        old = Path(name)
        new = old.with_name(re.sub('ce-dev(box)?|ce-', lambda m: 'om-' if m[0]=='ce-' else 'om', old.name))
        check(not exists(new), f'Target exists: {new}')
        if exists(old):
            check(om_kit._owned(old, False) and str(new) not in [p[1] for p in state['access']],
                    'Unsafe or ambiguous login policy.')
            state['access'].append([name, str(new)])
    check(any('sshd_config.d' in a for a, b in state['access']) and
            any(a.endswith('-owner') for a, b in state['access']), 'Missing managed SSH or sudo policy.')
    check(om_kit._owned(SSH, False) and SSH.read_text().splitlines().count('Include /etc/ssh/sshd_config.d/*.conf') == 1,
            'Unexpected SSH include. Review before moving.')
    if state['access']:
        inspect(lambda: login_inputs(state))
    candidate = SSH.with_name('.os-move-sshd_config')
    check(not os.path.lexists(candidate), f'Occupied SSH candidate: {candidate}')
    taken = {line.split()[0] for line in run('systemctl', 'list-unit-files', '--no-legend', '--no-pager', read=True).splitlines() if line.split()}
    for line in run('systemctl', 'list-units', '--all', '--no-legend', '--no-pager', read=True).splitlines():
        cols = line.lstrip('● ').split()
        if cols and not (len(cols) >= 4 and cols[1] == 'not-found' and cols[2] == 'inactive' and cols[3] == 'dead'):
            taken.add(cols[0])
    for unit in sorted(taken):
        check(not HERMES_INSTALL_UNIT.fullmatch(unit), f'Target unit is already loaded: {unit}')
    for old, new in unit_pairs(home):
        check(not exists(UNITS / new), f'Target unit exists: {new}')
        check(new not in taken, f'Target unit is already loaded: {new}')
        if exists(UNITS / old):
            check(om_kit._owned(UNITS / old, False), 'Unexpected unit type: ' + old)
            state['units'].append([old, new])
    for file in listing(UNITS, 'ce-*'):
        check(file.name.removesuffix('.d') in dict(state['units']), f'Unrecognized old unit: {file.name}')
    check(BIN.is_symlink() and BIN.resolve() == Path('/usr/local/lib/ce-dev/bin/omctl'),
            'Unrecognized installed command.')
    if BIN.is_symlink():
        state['entry'] = os.readlink(BIN)
    if LINK.is_symlink() and LINK.resolve().is_relative_to('/usr/local/lib/ce-dev'):
        state['alias'] = os.readlink(LINK)
    inspect(lambda: plan_files(state, check))
    inspect(lambda: check_staging(home))
    inspect(check_retirements)
    inspect(lambda: role_plan(state, check))
    owner = inspect(lambda: pwd.getpwnam(state['owner']))
    state['uid'], state['gid'] = (owner.pw_uid, owner.pw_gid) if owner else (None, None)
    inspect(lambda: browser_folders(state, inspect_only=True))
    inspect(lambda: browser_rest(state, refuse=True))
    inspect(lambda: move_agents.main(state, 'plan'))
    inspect(lambda: check_return_parents(state))
    inspect(lambda: check_download(state))
    require(not errors, 'Preflight refused:\n' + '\n'.join(dict.fromkeys(errors)))
    report_backup_exclusions(home)
    return state


OWN_MANAGED = (
    'access', 'admin', 'agent', 'browser', 'cert', 'disk', 'download', 'editor', 'gov', 'govf', 'govr', 'govx',
    'hermes', 'home', 'mariadb', 'monitor', 'operator', 'orca', 'owner', 'pm', 'postgresql',
    'preview', 'project', 'root', 'secrets', 'telegram', 'theme', 'workloads', 'workspace',
)


def managed_name(text):
    # Apply only to known OS paths, never to unrelated foreign paths or record format names.
    if 'ce-dev-analysts' in text:
        return text
    text = text.replace('/ce-dev-stage-d', '/om-hold').replace('/_ce-dev', '/_omctl')
    text = text.replace('/ce.slice', '/om.slice').replace('ce\\x2dbrowser.mount', 'om\\x2dbrowser.mount')
    text = text.replace('.ce_browser.json', '.om_browser.json')
    text = text.replace('/bash_completion.d/ce-dev', '/bash_completion.d/omctl')
    text = re.sub(r'(?<=[/.-])ce-(?:dev-|om-)', 'om-', text)
    text = re.sub(r'(?<=[/.-])ce-dev(?=[/.]|$)', 'om', text)
    return re.sub(r'(?<=[/.-])ce-(?=(?:' + '|'.join(OWN_MANAGED) + r')(?:[/.@_-]|$))', 'om-', text)


def relocated(path, moves):
    text = str(path)
    for old, new, *_ in moves:
        if text == old or text.startswith(old + '/'):
            return Path(new + text[len(old):])
    return path


def plan_files(state, check):
    home = Path(state['home'])
    files = managed_json(Path(LEDGER))
    present = {name for name in HERMES_FILES if exists(Path(name))}
    for name in HERMES_FILES:
        check(name not in present or name in files, f'Unrecorded managed Hermes file: {name}')
        check(not present or name in present, f'Missing managed Hermes file: {name}')
    paths = set()
    targets = set()
    for key, digest in files.items():
        path = Path(key)
        if any(path == home / rel for rel in move_agents.FILES):
            check(False, f'Agent settings in managed inventory: {key}')
            continue
        if not (path.is_absolute() and '..' not in path.parts and
                any(path.is_relative_to(p) for p in (Path('/etc'), Path('/usr/local'), home, Path('/home/ce-hermes')))):
            check(False, f'Unexpected managed path: {key}')
            continue
        if exists(path):
            check(path.is_file() and not path.is_symlink() and path.resolve() == path and
                    hashlib.sha256(path.read_bytes()).hexdigest() == digest, f'Managed file drift: {key}')
            paths.add(path)
        dest = Path(managed_name(key))
        if dest != path:
            check(not exists(dest) and dest not in targets, f'Target exists: {dest}')
            targets.add(dest)
    for old, new in state['units']:
        paths.add(UNITS / old)
        targets.add(UNITS / new)
    for old, new in state['access']:
        paths.add(Path(old))
        targets.add(Path(new))
    has_cap = exists(OLD / 'browser-download-cap.json')
    if has_cap or any(old.endswith('.mount') for old, _ in state['units']):
        import om_browser_download_cap as cap
        for dest in [cap.UDEV_RULE_PATH, *cap.DROPIN_PATHS]:
            original = Path(str(dest).replace('om-', 'ce-'))
            check((not has_cap or om_kit._owned(original, False)) and not exists(dest), 'Unexpected download mount policy.')
            if has_cap:
                paths.add(original)
            targets.add(dest)
    # Only recorded paths with known bytes can be retired, including a partial install.
    import om_browser_instances as browser
    sources, replacements, volatile = {}, {}, set()
    for kind, names in (('tmpfiles', 'admin browser hermes phone'), ('sysusers', 'admin browser hermes phone telegram')):
        parent = Path('/etc') / (kind + '.d')
        for stem in names.split():
            old = parent / ('ce-' + ('dev-phone' if stem == 'phone' else stem) + '.conf')
            dest = parent / f'om-{stem}.conf'
            if exists(old):
                check(old in paths and str(old) in files, f'Untracked startup definition: {old}')
                sources[str(old)] = files.get(str(old))
            check(not exists(dest), f'Target exists: {dest}')
            text = browser.render((TREE / 'kit/templates' / f'om-{stem}.{kind}').read_text(), browser.MAIN)
            replacements[str(dest)] = hashlib.sha256(text.encode()).hexdigest()
            for item in re.findall(r'(?m)^d\s+(/run/om-\S+)', text):
                volatile.update(str(p) for p in (Path(item), *Path(item).parents) if _is_run_path(p))
    state.update(creators=[sources, replacements], om_tmpfiles_dirs=sorted(volatile))
    state['originals'] = sorted(map(str, paths))
    state['targets'] = sorted(map(str, targets))
    state['ledger'] = {managed_name(k): v for k, v in files.items()}
    state['workspace'] = workspace_link(state)
    check(len(files) == len(state['ledger']), 'Two managed paths would merge.')
    for old, new in state['units']:
        if '@.' in old:
            continue
        active = run('systemctl', 'show', '-p', 'ActiveState', '--value', old, read=True).strip()
        if active == 'failed':
            check(False, f'Failed unit {old}: inspect `journalctl -u {old}`, resolve, then run `sudo systemctl reset-failed {old}`.')
            continue
        if old in SWEEPS:
            check(active in ('active', 'activating', 'deactivating', 'inactive'),
                  f'Unit is not settled ({active}): {old}; wait for it to finish or inspect `systemctl status {old}`.')
            continue
        check(active in ('active', 'inactive'),
              f'Unit is not settled ({active}): {old}; wait for it to finish or inspect `systemctl status {old}`.')
        if active == 'active':
            state['active'].append(old)
        if run('systemctl', 'show', '-p', 'UnitFileState', '--value', old, read=True).strip() == 'enabled':
            state['enabled'].append(old)


def backup_excludes(home):
    return {'/var/cache/ce-dev', '/var/cache/ce-hermes-build', str(Path(home) / '.cache/ce-dev'),
            '/home/.ce-browser-downloads', '/usr/local/lib/ce-dev', '/opt/ce-hermes'}

def backup_subtree_excludes(home):
    return ('/var/lib/ce-dev/rollback', str(Path(home) / '.local/state/ce-dev/installers'),
            '/var/lib/ce-dev/orca-update', '/home/ce-dev-phone/store',
            str(Path(home) / '.local/share/ce-browser/rollback'))

def tar_exclude_args(home):
    return ['--anchored', '--no-wildcards', *('--exclude=' + p.lstrip('/') for p in backup_subtree_excludes(home))]


def dir_bytes(path, *, excluded=(), device=None, errors=None):
    errors = [] if errors is None else errors
    def failed(exc):
        if not isinstance(exc, FileNotFoundError):
            errors.append(f'Unreadable backup path: {exc.filename}')
    total = 0
    for root, dirs, files in os.walk(path, followlinks=False, onerror=failed):
        if root in excluded:
            dirs.clear()
            continue
        folders = set(dirs)
        for name in dirs + files:
            full = os.path.join(root, name)
            info = None if full in excluded else _lstat_opt(full, errors, 'backup path')
            if name in folders:
                if info is None or stat.S_ISLNK(info.st_mode) or (device is not None and info.st_dev != device):
                    dirs.remove(name)
            elif info and stat.S_ISREG(info.st_mode):
                total += info.st_size
    return total

def report_backup_exclusions(home):
    for p in backup_subtree_excludes(home):
        path = Path(p)
        if exists(path):
            print(f'Backup skip: {p} ({dir_bytes(path) / (1024 * 1024):.1f} MiB) — comes back by renaming', flush=True)
    if exists(Path('/home/ce-dev-phone/store')):
        print('The phone loads its image again at the first start (about 1.2 GB)', flush=True)


def check_backup_space(home, *, base=BASE, roots=None):
    """Read-only free-space check: measure real live bytes of backup roots and require headroom."""
    excluded = backup_excludes(home) | set(backup_subtree_excludes(home))
    if roots is None:
        roots = sorted({
            '/home/ce-hermes', '/var/lib/ce-dev/hermes', '/etc/hermes',
            *(str(old) for old, _ in paths(home) if not str(old).startswith('/run/') and str(old) not in excluded),
        })
    total, errors = 0, []
    for key in archive_roots(roots):
        p = Path(key)
        pi = _lstat_opt(p, errors, 'backup path')
        if pi is None:
            continue
        if stat.S_ISREG(pi.st_mode):
            total += pi.st_size
        elif stat.S_ISDIR(pi.st_mode):
            total += dir_bytes(p, excluded=excluded, device=pi.st_dev, errors=errors)
    if errors:
        return errors
    probe = base if exists(base) else base.parent
    while not exists(probe) and probe != probe.parent:
        probe = probe.parent
    stv = os.statvfs(probe)
    free = stv.f_bavail * stv.f_frsize
    need = int(total * 1.25) + 256 * 1024 * 1024
    print(f'Backup space check: measured={total // (1024 * 1024)} MiB, need={need // (1024 * 1024)} MiB, '
          f'free={free // (1024 * 1024)} MiB on {probe}', flush=True)
    if free < need:
        return [f'Insufficient free space for before.tar on {probe}: measured {total} B, need {need} B, free {free} B.']
    return []


def verify_hermes_backup(archive, *, hermes_home=Path('/home/ce-hermes')):
    """Compare live stopped Hermes regular-file count and SHA-256 digests against before.tar."""
    if not exists(hermes_home) or not hermes_home.is_dir():
        return {'files': 0, 'bytes': 0}
    prefix = str(hermes_home).lstrip('/')
    live = {}
    total_bytes = 0
    def _hermes_walk_err(exc):
        raise ValueError(f'Unreadable Hermes path during backup verify: {exc.filename}')
    for dp, dns, fns in os.walk(hermes_home, followlinks=False, onerror=_hermes_walk_err):
        dns[:] = [d for d in sorted(dns) if not Path(dp, d).is_symlink()]
        for fn in sorted(fns):
            fp = Path(dp, fn)
            st = fp.lstat()
            if not stat.S_ISREG(st.st_mode):
                continue
            rel = str(fp).lstrip('/')
            with fp.open('rb') as stream:
                live[rel] = hashlib.file_digest(stream, 'sha256').hexdigest()
            total_bytes += st.st_size
    archived = {}
    with tarfile.open(archive, 'r') as tf:
        for member in tf.getmembers():
            name = member.name.lstrip('./')
            if member.isfile() and (name == prefix or name.startswith(prefix + '/')):
                src = tf.extractfile(member)
                require(src is not None, f'Unreadable Hermes member in before.tar: {name}')
                archived[name] = hashlib.file_digest(src, 'sha256').hexdigest()
    if len(live) != len(archived) or live != archived:
        missing = sorted(set(live) - set(archived))[:5]
        extra = sorted(set(archived) - set(live))[:5]
        changed = sorted(k for k in (set(live) & set(archived)) if live[k] != archived[k])[:5]
        raise ValueError(
            f'Hermes backup read-back mismatch (live={len(live)}, archived={len(archived)}, '
            f'missing={missing}, extra={extra}, changed={changed}).'
        )
    return {'files': len(live), 'bytes': total_bytes}


def archive_roots(names):
    return [n for n in sorted(names) if not any(str(p) in names for p in Path(n).parents)]

def backup(state):
    check_download(state, stopped=True)
    if 'workspace' in state:
        require(workspace_link(state) == state['workspace'], f'Changed link: {HERMES_TREES[0]}/workspace/AGENTS.md')
    started = time.monotonic()
    sp_errs = check_backup_space(state['home'])
    require(not sp_errs, '\n'.join(sp_errs))
    excluded = backup_excludes(state['home'])
    subtrees = backup_subtree_excludes(state['home'])
    state['backup_excluded'] = sorted(p for p in (*excluded, *subtrees) if exists(Path(p)))
    state['hermes_backup'] = sorted(p for p in (*HERMES_TREES, *HERMES_FILES) if exists(Path(p)))
    state['release_state'] = [p for p in RELEASE_STATE if exists(Path(p))]
    check_return_parents(state)
    names = {'/etc/passwd', '/etc/shadow', '/etc/group', '/etc/gshadow', LEDGER,
             *state['originals'], *state['edits'], *state['hermes_backup'], *state['release_state']}
    names.update(old for old, new, *_ in state['moves'] if not old.startswith('/run/') and old not in excluded)
    # Do not descend through unrelated mounts or copy transient sockets.
    roots = [n.lstrip('/') for n in archive_roots(names) if exists(Path(n))]
    archive = BASE / 'before.tar'
    if exists(archive):
        mutate(archive, archive.lstat(), BASE / f'before-orphan-{time.time_ns()}.tar')
    excl = tar_exclude_args(state['home'])
    service_barrier(False)
    check_writers([Path(p[0]) for p in state['moves'] if not _is_run_path(p[0])], forward=True)
    run('tar', '--acls', '--xattrs', '--one-file-system', '--sparse', *excl, '-cpf', archive, '-C', '/', '--', *roots)
    run('tar', '--acls', '--xattrs', '--compare', *excl, '-f', archive, '-C', '/')
    state['hermes_backup_verified'] = verify_hermes_backup(archive)
    if link := state.get('workspace'):
        name = HERMES_TREES[0].lstrip('/') + '/workspace/AGENTS.md'
        with tarfile.open(archive) as tf:
            entry = tf.getmember(name)
            require(entry.issym() and [entry.linkname, entry.uid, entry.gid] == link[:3], f'Wrong backup: /{name}')
    restore_members(archive, *restore_set(state))
    with archive.open('rb') as stream:
        os.fsync(stream.fileno())
        state['backup'] = hashlib.file_digest(stream, 'sha256').hexdigest()
    state['backup_number'] = str(time.time_ns())
    state['backup_seconds'] = round(time.monotonic() - started, 3)


def check_access(candidate=None):
    from om_policy import sshd_violations
    args = ('-f', str(candidate)) if candidate else ()
    run('visudo', '-c')
    run('sshd', '-t', *args)
    require(not sshd_violations(run('sshd', '-T', *args, read=True)), 'Unexpected effective SSH policy.')

def publish_ssh(text, mode, state=None):
    candidate = SSH.with_name('.os-move-sshd_config')
    _, previous = om_manage.read_regular_stable(SSH, require_single_link=True)
    undo = state is not None and 'reversing' in state
    if exists(candidate):
        info = candidate.lstat()
        saved = (state or {}).get('ssh_candidate')
        if saved and list(move_agents.stat_key(info)) == saved[0] and stat.S_ISREG(info.st_mode):
            current, raw = om_manage.read_regular_stable(candidate, require_single_link=True)
            if hashlib.sha256(raw).hexdigest() == saved[1]:
                mutate(candidate, current)
        if exists(candidate):
            require(undo, f'Occupied SSH candidate: {candidate}')
            check_writers([candidate])
            park_return(state, candidate, candidate.lstat())
    parent = open_parent(candidate, state)
    try:
        fd = os.open(candidate.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(text.encode())
            stream.flush()
            os.fchmod(fd, mode)
            os.fsync(fd)
            info = os.fstat(fd)
        os.fsync(parent)
        if state is not None:
            state['ssh_candidate'] = [list(move_agents.stat_key(info)), hashlib.sha256(text.encode()).hexdigest()]
            save(state, *state['last'])
        try:
            check_access(candidate)
            require(om_manage.read_regular_stable(SSH, require_single_link=True)[1] == previous,
                    f'Changing SSH file: {SSH}')
            require(move_agents.stat_key(os.lstat(candidate.name, dir_fd=parent)) == move_agents.stat_key(info),
                    f'Changed SSH candidate: {candidate}')
            mutate(candidate, info, SSH, replace=True, fd=parent)
            run('systemctl', 'reload', 'sshd')
        finally:
            if exists(candidate) and move_agents.stat_key(candidate.lstat()) == move_agents.stat_key(info):
                mutate(candidate, info, fd=parent)
            if state is not None:
                state.pop('ssh_candidate', None)
    finally:
        os.close(parent)

def stage_sshd_backup(state):
    if state.get('sshd_backup'):
        return
    require(om_kit._owned(SSH, False), 'Unsafe sshd_config.')
    info, raw = om_manage.read_regular_stable(SSH, require_single_link=True)
    mode = stat.S_IMODE(info.st_mode)
    name = f'original-sshd-{time.time_ns()}'
    store.write_atomic(BASE / name, raw)
    state['sshd_backup'] = {'name': name, 'sha256': hashlib.sha256(raw).hexdigest(), 'mode': mode}

def read_sshd_backup(state):
    meta = state.get('sshd_backup')
    if not isinstance(meta, dict):
        return None
    name, digest, mode = meta.get('name'), meta.get('sha256'), meta.get('mode')
    if not (isinstance(name, str) and name and '/' not in name and name not in ('.', '..')
            and isinstance(digest, str) and len(digest) == 64 and isinstance(mode, int)):
        return None
    path = BASE / name
    if not exists(path) or not om_kit._owned(path, False):
        return None
    raw = path.read_bytes()
    return (raw, mode) if hashlib.sha256(raw).hexdigest() == digest else None

def login_inputs(state, *, undo=False, probe=False):
    folder = SSH.with_name('sshd_config.d')
    checked_dir(folder)
    pairs = {Path(a): Path(b) for a, b in state['access']}
    inputs, drops = {}, listing(folder, '*.conf')
    require(probe or len(pairs.keys() & set(drops)) == 1, 'Expected exactly one managed SSH include.')
    for path in dict.fromkeys(drops if probe else [*drops, *pairs, *(p for p in pairs.values() if exists(p))]):
        source, rel = path, 'usr/lib/systemd/sshd_config.d/20-systemd-userdb.conf'
        if path == folder / '20-systemd-userdb.conf' and path.is_symlink():
            require(path not in pairs and path not in pairs.values() and path.lstat().st_uid == om_kit.PROTECTED_OWNER
                    and os.readlink(path) == '../../../' + rel, f'Unsafe login file: {path}')
            source = folder.parents[2] / rel
            checked_dir(source.parent)
        require(re.fullmatch(r'[A-Za-z0-9_.-]+', path.name) and om_kit._owned(source, False), f'Unsafe login file: {path}')
        info, raw = om_manage.read_regular_stable(source, require_single_link=True)
        require(info is not None, f'Missing login file: {path}')
        inputs[path] = (raw, stat.S_IMODE(info.st_mode))
    for old, new in pairs.items():
        require(probe or undo or new not in inputs or inputs[new] == inputs[old], 'Login policy changed.')
        if old.parent == folder:
            digest = hashlib.sha256(inputs[old][0]).hexdigest() if old in inputs else state['ssh_inputs'][str(old)][0]
            require(all(hashlib.sha256(inputs[p][0]).hexdigest() != digest for p in set(drops) - {old, new}), 'Duplicate SSH policy.')
    return inputs, pairs, drops

def login_hashes(inputs, pairs):
    expected = {**inputs, **{b: inputs[a] for a, b in pairs.items()}}
    return {str(p): [hashlib.sha256(data).hexdigest(), mode, p.is_symlink()] for p, (data, mode) in expected.items()}

def access(state):
    inputs, pairs, drops = login_inputs(state)
    state['ssh_inputs'] = login_hashes(inputs, pairs)
    stage_sshd_backup(state)
    loaded = read_sshd_backup(state)
    require(loaded is not None, 'Saved original sshd_config missing or changed.')
    raw, mode = loaded
    wildcard = 'Include /etc/ssh/sshd_config.d/*.conf'
    require(raw.decode().splitlines().count(wildcard) == 1, 'Unexpected SSH include.')
    final = sorted({pairs.get(p, p) for p in drops})
    text = raw.decode().replace(wildcard, '\n'.join('Include ' + str(p) for p in final))
    state['ssh_checked'] = hashlib.sha256(text.encode()).hexdigest()
    save(state, 'access', 'backup-ready')
    for old, new in pairs.items():
        if new not in inputs:
            checked_dir(new.parent)
            store.write_atomic(new, *inputs[old])
    publish_ssh(text, mode, state)
    state['login_after'] = time.clock_gettime(time.CLOCK_BOOTTIME)
    state['boot'] = boot_id()

def fresh_login(state):
    require(os.environ.get('SUDO_USER') == state['owner'] and boot_id() == state['boot'],
            'Use sudo from a new owner SSH login after the access check.')
    pid = os.getppid()
    while pid > 1:
        proc = Path('/proc') / str(pid)
        fields = (proc / 'stat').read_text().rsplit(')', 1)[1].split()
        if (proc / 'exe').resolve().name in ('sshd', 'sshd-session'):
            require(int(fields[19]) / os.sysconf('SC_CLK_TCK') > state['login_after'],
                    'Open a fresh SSH connection without multiplexing.')
            run('runuser', '-u', state['owner'], '--', 'sudo', '-n', '/usr/bin/true')
            return [pid, fields[19]]
        pid = int(fields[1])
    raise ValueError('No fresh SSH login found.')


def control(action, units):
    if units:
        if action in ('enable', 'disable'):
            checked_dir(UNITS)
        run('systemctl', action, *units)

def guarded_units():
    return {u for pair in shipped_unit_pairs() for u in pair if u.endswith(('.timer', '.path', '.socket', '.service'))} | set(KEEP_ENABLED)

def start_guard(state, phase):
    """Journal the two persistent switches before arming either. Rescue never needs a guarded unit."""
    lifting = phase == 'lift'
    if lifting and 'guard' not in state:
        return
    units = sorted(guarded_units())
    if 'guard' not in state:
        state['guard'] = {'name': 'os-move-' + os.urandom(12).hex(),
                          'dirs': [u for u in units if not exists(UNITS / (u + '.d'))]}
    name = state['guard']['name']
    require(re.fullmatch('os-move-[0-9a-f]{24}', name), 'Invalid start guard identity.')
    step = ('back-' if 'reversing' in state else '') + 'guard-' + phase
    save(state, step, 'pending')
    def marker(group):
        return UNITS / f'.{name}-{group}'
    def write(path, text):
        checked_dir(path.parent)
        if exists(path):
            info, raw = om_manage.read_regular_stable(path, require_single_link=True)
            require(om_kit._owned(path, False) and raw == text.encode(), f'Changed start guard: {path}')
            if lifting:
                mutate(path, info)
        elif not lifting:
            store.write_atomic(path, text.encode(), 0o644)
    checks = {}
    for unit in units:
        folder = UNITS / (unit + '.d')
        if not lifting:
            checked_dir(UNITS)
            folder.mkdir(mode=0o755, exist_ok=True)
        elif not exists(folder):
            continue
        switch = marker('triggers' if unit.endswith(('.timer', '.path')) else 'services')
        drop = folder / ('zzzz-' + name + '.conf')
        write(drop, f'[Unit]\nConditionPathExists=!{switch}\n')
        if lifting and unit in state['guard']['dirs']:
            with contextlib.suppress(OSError):
                mutate(folder, folder.lstat())
        if exists(UNITS / unit):
            checks[unit.replace('@.', '@osmove.')] = switch
    for group in ('triggers', 'services'):
        if lifting or group == phase or phase == 'services':
            write(marker(group), name + '\n')
    run('systemctl', 'daemon-reload', timeout=30)
    for unit, switch in checks.items():
        encoded = re.sub('[^a-zA-Z0-9]', lambda m: f'_{ord(m[0]):02x}', unit)
        reply = run('busctl', '--json=short', 'get-property', 'org.freedesktop.systemd1',
                    '/org/freedesktop/systemd1/unit/' + encoded, 'org.freedesktop.systemd1.Unit',
                    'Conditions', read=True, timeout=5)
        conditions = json.loads(reply)['data']
        present = any(c[:4] == ['ConditionPathExists', False, True, str(switch)] for c in conditions)
        require(present != lifting, f'Cannot verify loaded start guard: {unit}')
    save(state, step, 'done')

def lift_and_start(state, units):
    from om_policy import unit_properties
    sockets = {u for u in units if u.endswith('.socket')}
    if 'reversing' in state and 'guard' in state and sockets:
        report = run('systemctl', 'show', '--all', '-p', 'Id,ActiveState,Accept,Triggers', *sorted(sockets), read=True, timeout=30)
        rows = {r.get('Id'): r for r in map(unit_properties, report.strip().split('\n\n'))}
        require(rows.keys() == sockets and all(r.get('ActiveState') for r in rows.values()), 'Incomplete listener inventory.')
        services = set()
        for name, row in rows.items():
            if row.get('ActiveState') == 'active' or row.get('Accept') == 'yes':
                continue
            target = row.get('Triggers', '')
            require(row.get('Accept') == 'no' and target.endswith('.service') and target in guarded_units(),
                    f'Cannot verify service for {name}: {target}')
            services.add(target)
        if services and (busy := services.intersection(active_units())):
            start_guard(state, 'services')
            for unit in sorted(busy):
                try:
                    control('stop', [unit])
                except (OSError, subprocess.SubprocessError) as exc:
                    raise ValueError(f'Cannot stop {unit} before restarting listeners.') from exc
    start_guard(state, 'lift')
    try:
        control('start', units)
    except (OSError, subprocess.SubprocessError):
        print('Start failed after lifting guards: ' + ', '.join(units), file=sys.stderr, flush=True)
        raise
    if 'guard' in state and units:
        report = run('systemctl', 'show', '--all', '-p', 'Id,ActiveState,ConditionResult,Type,Result', *units, read=True, timeout=30)
        ready = set()
        for row in map(unit_properties, report.strip().split('\n\n')):
            settled = row.get('Type') == 'oneshot' and row.get('Result') == 'success' and row.get('ConditionResult') == 'yes'
            if row.get('ActiveState') == 'active' or (row.get('ActiveState') == 'inactive' and settled):
                ready.add(row['Id'])
        require(not set(units) - ready, 'Failed after lifting guards: ' + ', '.join(sorted(set(units) - ready)))

def admission_patterns(*, undo):
    units = {new: old for old, new in shipped_unit_pairs()}
    patterns = []
    for new, old in units.items():
        socket = new.removesuffix('@.service') + '.socket'
        if new.endswith('@.service') and socket in units and re.search(
                r'(?m)^\s*Accept\s*=\s*yes\s*$', (TREE / 'kit/templates' / socket).read_text()):
            patterns.append((new if undo else old).replace('@.', '@*.'))
    require(patterns, 'Cannot find the shipped admission handlers.')
    return patterns

def wait_busy(read, timeout, label, interval=1, *, retry_timeout=False):
    deadline = time.monotonic() + HANDLER_WAIT
    remaining = read(timeout)
    if remaining:
        names = ', '.join(remaining) if isinstance(remaining, list) else remaining
        print(f'Waiting up to {HANDLER_WAIT:g} seconds for {label}: {names}', file=sys.stderr, flush=True)
    while remaining and (left := deadline - time.monotonic()) > 0:
        time.sleep(min(interval, left))
        if (left := deadline - time.monotonic()) > 0:
            try:
                remaining = read(min(timeout, left))
            except subprocess.TimeoutExpired:
                if not retry_timeout and time.monotonic() < deadline:
                    raise
                continue  # Only a successful read may replace the last known blockers.
    return remaining

def check_admission_handlers(*, undo=False, old=False, state=None):
    patterns = admission_patterns(undo=undo and not old)
    def busy(timeout):
        live = active_units(timeout / 2)
        names = [u for u in live if not u.endswith('@.service') and any(fnmatch.fnmatchcase(u, p) for p in patterns)]
        if names and undo and state is not None and state.get('last') != ['back-requests', 'waiting']:
            for u in names:
                print(u, 'PID', live[u].get('MainPID', '?'), 'start', live[u].get('ExecMainStartTimestamp', '?'), file=sys.stderr)
            save(state, 'back-requests', 'waiting')
        return ', '.join(names)
    def read(timeout):
        try:
            return busy(timeout)
        except (OSError, ValueError, subprocess.SubprocessError):
            if timeout < 5:
                raise
            return busy(timeout)
    try:
        remaining = wait_busy(read, 5, 'requests', retry_timeout=True)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        if not undo:
            raise
        if state is not None:
            save(state, 'back-requests', 'unreadable')
        remaining = f'Cannot read admission handlers: {exc}'
    if remaining:
        require(not undo, f'Return waiting for requests: {remaining}. Nothing was moved in this attempt. '
                'Each running request ends by itself after at most 30 minutes. End nothing by hand. Then repeat the same --back line.')
        raise ValueError(f'Requests still busy: {remaining}. The rename is undoing itself and nothing was moved. '
                         'After undo finishes, wait a few minutes and start again with the move line.')
    if undo and state is not None:
        save(state, 'back-requests', 'done')

def slice_inventory(timeout=15):
    return run('systemctl', 'show', '--all', '-p', 'Id,Slice,ActiveState,Job,ControlGroup,MainPID,ExecMainStartTimestamp', '*', read=True, timeout=timeout)

def active_units(timeout=15):
    from om_policy import unit_properties
    busy = {}
    for block in slice_inventory(timeout).strip().split('\n\n'):
        row = unit_properties(block)
        unit = row.get('Id')
        require(unit and row.get('ActiveState') and 'Job' in row and
                ('Slice' in row or not unit.endswith(('.scope', '.service'))), 'Incomplete systemd slice inventory.')
        if row['Job'] not in ('', '0') or row['ActiveState'] not in ('inactive', 'failed'):
            busy[unit] = row
    return busy

def managed_jobs():
    owned = guarded_units()
    return {u: row for u, row in active_units().items()
            if OLD_HERMES_HELPER.fullmatch(u) or re.sub(r'@.+\.', '@.', u) in owned}

def service_barrier(undo, *, stopping=False):
    jobs = managed_jobs()
    late = {u for u, row in jobs.items() if stopping and u.endswith('.service') and '@' not in u
            and u not in KEEP_ENABLED and u not in (*SWEEPS, *OM_SWEEPS) and row['Job'] in ('', '0')
            and u in {pair[undo] for pair in shipped_unit_pairs()}}
    require(not jobs.keys() - late, 'Starts still active or queued: ' + ', '.join(sorted(jobs.keys() - late)))
    return late

def slice_members(undo, empty, timeout):
    import om_orca_proc as procs
    prefix = 'om' if undo else 'ce'
    allowed = {pair[undo] for pair in shipped_unit_pairs()}
    foreign = []
    for unit, row in active_units(timeout).items():
        parent = row.get('Slice', '')
        if OLD_HERMES_HELPER.fullmatch(unit) or parent == prefix + '.slice' or parent.startswith(prefix + '-') or (
                row.get('ControlGroup', '').startswith('/' + prefix + '.slice/')):
            if not (unit in allowed and (not empty or unit.endswith('.slice'))
                    or undo and not empty and HERMES_INSTALL_UNIT.fullmatch(unit)):
                foreign.append(unit)
    if empty:
        foreign.extend(f'pid {p}' for p in procs.cgroup_pids('/' + prefix + '.slice'))
    return ', '.join(foreign)

def check_slices(undo, *, empty=False):
    foreign = wait_busy(lambda timeout: slice_members(undo, empty, timeout), 15, 'slice members', 0.2)
    require(not foreign, 'Busy slice members: ' + foreign +
            '. For old Hermes helpers wait, then the same line again. Otherwise let them finish or arrange an approved stop.')

def wait_sweeps(sweeps, undo, warned, *, final=False):
    if not sweeps:
        return
    deadline = time.monotonic() + (15 if final else 300)
    def left():
        seconds = deadline - time.monotonic()
        require(seconds > 0, 'Scheduled job did not finish: ' + ', '.join(sweeps))
        return seconds
    if not final:
        busy = [u for u in sweeps if unit_active(u, left()) in ('active', 'activating', 'deactivating')]
        if busy:
            print('Allowing up to 300 seconds for scheduled jobs: ' + ', '.join(busy), file=sys.stderr, flush=True)
        if barrier := (busy if undo else sweeps):
            try:
                subprocess.run(['systemd-run', '--wait', '--collect', '-p', 'After=' + ' '.join(barrier),
                                '/usr/bin/true'], env=ENV, timeout=left(), check=True)
            except subprocess.TimeoutExpired:
                raise ValueError('Scheduled job did not finish: ' + ', '.join(barrier)) from None
    for u in sweeps:
        st = unit_active(u, left())
        require(st in ('inactive', 'failed') or (undo and st == ''), 'Scheduled job did not finish: ' + u)
        if st == 'failed' and not undo and u in SWEEPS[1:]:
            run('systemctl', 'reset-failed', u, timeout=left())
        if st == 'failed' and u in (SWEEPS[0], OM_SWEEPS[0]) and u not in warned:
            print('Scheduled job failed: ' + u, file=sys.stderr, flush=True)
            warned.add(u)

def stop_units(state, units, undo=False):
    start_guard(state, 'triggers')
    installed = units if undo else dict(state.get('units', ()))
    sweeps, warned = [u for u in (OM_SWEEPS if undo else SWEEPS) if u in installed], set()
    if triggers := [u for u in dict.fromkeys([*units, *installed]) if u.endswith(('.timer', '.path'))]:
        control('stop', triggers)
    wait_sweeps(sweeps, undo, warned)
    start_guard(state, 'services')
    if sockets := [u for u in dict.fromkeys([*units, *installed]) if u.endswith('.socket')]:
        control('stop', sockets)
    if undo or any(u.endswith('.socket') for u in installed):
        check_admission_handlers(undo=undo, state=state)
    wait_sweeps(sweeps, undo, warned)
    if triggers:
        control('stop', triggers)
        wait_sweeps(sweeps, undo, warned, final=True)
    var = DATA if undo and exists(DATA) else Path('/var/lib/ce-dev')
    problems = check_open_ops(var) if undo else wait_busy(lambda _: check_open_ops(var, waiting=True), 0, 'operations')
    require(undo or not problems, 'Open admin operation blocks move:\n' + '\n'.join(problems))
    check_slices(undo)
    late = service_barrier(undo, stopping=True)
    if services := [u for u in dict.fromkeys([*units, *sorted(late)]) if u.endswith(('.service', '.mount')) and u not in sweeps]:
        control('stop', services)
    if undo:
        stop_hermes_install_units()
    service_barrier(undo)
    check_slices(undo, empty=True)
    if slices := [u for u in units if u.endswith('.slice')]:
        control('stop', slices)
    if undo:
        for u in (unit for unit in units if not unit.endswith('.slice')):
            st = unit_active(u)
            require(st not in ('active', 'activating', 'deactivating'), f'Unit did not stop: {u} ({st})')
        for problem in sorted(set(problems + check_open_ops(var))):
            detail = problem.removeprefix('Open or unknown admin operation blocks move: ')
            print('Open admin operation left as it is: ' + detail, file=sys.stderr, flush=True)

def check_window(root):
    window = root / 'browser-policies/ce-cert-window.json'
    if exists(window):
        require(om_kit._owned(window, False) and json.loads(window.read_bytes()) == {'SSLErrorOverrideAllowedForOrigins': []},
                f'Close the certificate window before moving: {window}')
def quiesce(state):
    check_window(OLD)
    stop_units(state, state['active'])
    for p, ino in state.get('planned_roots', {}).items():
        path = Path(p)
        require((path.lstat().st_ino if exists(path) else None) == ino, f'Source changed during login: {p}')
    if 'download_mount' in state:
        require(not os.path.ismount(state['download_mount'][0]), 'Downloads did not unmount.')
    control('disable', [*state['enabled'], *state.get('keep_enabled', ())])
    state['boot'] = boot_id()
    state['records'] = records(state['home'], Path('/var/lib/ce-dev'))
    for pair in [*state['moves'], *([state['phone_store']] if len(state.get('phone_store', ())) == 3 else [])]:
        path = Path(pair[0])
        if not exists(path) and str(path).startswith('/run/'):
            continue  # systemd has removed its RuntimeDirectory
        info = path.lstat()
        require(stat.S_ISDIR(info.st_mode) and not os.path.ismount(path), f'Busy or unsafe directory: {path}')
        pair.extend([info.st_dev, info.st_ino])


def run_logged(log_path, *args):
    fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, 'ab') as log:
        log.write(f'\n=== {args!r} ===\n'.encode())
        log.flush()
        res = subprocess.run(args, env=ENV, cwd='/', stdout=log, stderr=subprocess.STDOUT)
        os.fsync(log.fileno())
    if res.returncode != 0:
        raise ValueError(f'{Path(args[0]).name} failed (exit {res.returncode}); full log: {log_path}')


def install(proof):
    """Hand the verified bytes to the existing protected manual installer."""
    parent = DATA / 'release-src' / (proof['commit'][:12] + '-' + str(time.time_ns()))
    source = parent / 'tree'
    parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    checked_dir(parent)
    if not exists(source):
        stage = parent / ('stage-' + str(time.time_ns()))
        shutil.copytree(TREE, stage, symlinks=True)
        mutate(stage, stage.lstat(), source)
    checked_dir(source)
    require(protected.verify_manifest_tree(source)[1] == proof['manifest_digest'], 'Staged copy changed.')
    om_kit._save(parent, dict(proof, path=str(source), origin='manual'))
    log_path = BASE / f'install-{time.time_ns()}.log'
    import om_release
    require(om_release._in_layout_move(), 'Installer did not recognize active layout move.')
    check_retirements(installed=True)
    check_staging(om_settings.load(NEW / 'settings.toml', check_machine=True)['home'])
    run_logged(log_path, '/usr/bin/python3', '-IB', source / 'kit/bin/omctl', 'host', 'update', 'apply', '--no-pull', '--yes')
    run_logged(log_path, BIN, 'host', 'update', 'integrity')
    require(om_kit.installed_release().get('source_commit') == proof['commit'], 'Wrong installed release.')


def policy_directory(state, undo=False):
    folder = NEW / 'browser-policies'
    parked = NEW / '.os-before-browser-policies'
    if not undo:
        check_window(NEW)
        require(not exists(parked), f'Target exists: {parked}')
        original = folder.lstat() if exists(folder) else None
        require(not original or stat.S_ISDIR(original.st_mode), f'Unsafe policy directory: {folder}')
        state['policy'] = [original.st_dev, original.st_ino] if original else []
        state['originals'] = [p for p in state['originals'] if not Path(p).is_relative_to(OLD / folder.name)]
        state['targets'] = [p for p in state['targets'] if not Path(p).is_relative_to(folder)]
        save(state, 'policy-save', 'pending')
        if original:
            rename(folder, parked, *state['policy'])
        folder.mkdir()
        om_manage._sync_parent(folder)
        save(state, 'policy-save', 'done')
    elif state['policy']:
        rename(parked, folder, *state['policy'], aside=state['aside'], state=state,
               final_parent=OLD, boot_changed=state.get('boot') != boot_id())
    elif exists(folder):
        move_aside(folder, '.os-return-browser-policies-' + str(time.time_ns()), state['aside'], state=state, final_parent=OLD)

def keep_copy(copy, raw, notice):
    prior, data = om_manage.read_regular_stable(copy, require_single_link=True)
    if prior is None:
        checked_dir(copy.parent)
        store.write_atomic(copy, raw)
    else:
        require(om_kit._owned(copy, False) and stat.S_IMODE(prior.st_mode) == 0o600 and data == raw, f'Unsafe copy: {copy}')
    print(f'{notice} {copy}', file=sys.stderr, flush=True)

def login_repairs(state):
    """Prove all needed partners before writing any original, including on a retry."""
    repairs = []
    for source, partner in state['access']:
        old, new = Path(source), Path(partner)
        expected = state.get('ssh_inputs', {}).get(source)
        require(expected, f'Login conflict: no recorded proof for {old}')
        info, raw = om_manage.read_regular_stable(old, require_single_link=True)
        if info:
            require(om_kit._owned(old, False), f'Unsafe login file: {old}')
            if login_hashes({old: (raw, stat.S_IMODE(info.st_mode))}, {})[source] == expected:
                continue
        check_writers([old, new])
        require(om_kit._owned(new, False), f'Login conflict: unsafe or missing partner {new}')
        saved, data = om_manage.read_regular_stable(new, require_single_link=True)
        require(saved and login_hashes({new: (data, stat.S_IMODE(saved.st_mode))}, {})[partner] ==
                expected == state['ssh_inputs'].get(partner), f'Login conflict: unproved partner {new}')
        repairs.append((old, info, raw, data, expected[1]))
    return repairs

def check_proof(state, *, undo=False, final=False, publish=False):
    if 'ssh_inputs' not in state:
        return login_inputs(state, undo=True) if publish else None
    try:
        restoring = 'files' in state.get('attempted', ()) and 'back-restore' not in state['done']
        if undo and not publish and not restoring:
            restoring = bool(login_repairs(state))
        inputs, pairs, drops = login_inputs(state, undo=undo, probe=final or (undo and restoring and not publish))
        wanted = state['ssh_inputs']
        if final:
            wanted = {p: v for p, v in wanted.items() if Path(p).parent == SSH.with_name('sshd_config.d') and Path(p) not in pairs}
        actual = login_hashes(inputs, {})
        if undo and publish:
            for old in pairs:
                require(str(old) in wanted and actual.get(str(old)) == wanted[str(old)],
                        f'Missing or changed managed login file: {old}')
        for path in actual.keys() | wanted.keys():
            if undo and (Path(path) in pairs or Path(path) in pairs.values()):
                continue
            if actual.get(path) != wanted.get(path):
                require(undo and (not Path(path).is_symlink() or wanted.get(path, [False])[-1]), f'SSH input changed: {path}')
                print(f'Leaving changed SSH input as found: {path}', file=sys.stderr)
        info, raw = om_manage.read_regular_stable(SSH, require_single_link=True)
        require(info and om_kit._owned(SSH, False), f'Unsafe login file: {SSH}')
        digest, mode = hashlib.sha256(raw).hexdigest(), stat.S_IMODE(info.st_mode)
        if not undo:
            require(mode == state['sshd_backup']['mode'] and digest == state['ssh_checked'], f'SSH config changed: {SSH}')
        elif publish and digest not in (state['sshd_backup']['sha256'], state.get('ssh_checked'), state.get('ssh_return')):
            copy = BASE / ('edited-sshd-' + digest)
            keep_copy(copy, raw, f'{SSH} ({mode:04o}), your edit is not active. Saved at')
        return inputs, pairs, drops
    except (ValueError, OSError) as exc:
        raise ValueError(f'Login conflict: {exc}. Keep the current session open. A person must decide about the file.') from exc

def prepare_files(state):
    check_proof(state)
    if any(a == str(OLD) and b == str(NEW) for a, b, *_ in state['moves']):
        policy_directory(state)
    ledger = DATA / 'install-files.json'
    om_manage.atomic(ledger, json.dumps(state['ledger'], indent=2) + '\n', 0o600)
    for pair in state['access']:
        old, new = map(Path, pair)
        require(om_kit._owned(new, False), 'New login policy disappeared.')
        if exists(old):
            require(old.read_bytes() == new.read_bytes(), 'Login policy changed after verification.')
            mutate(old, old.lstat())
    loaded = read_sshd_backup(state)
    require(loaded is not None, 'Saved original sshd_config missing or changed.')
    check_proof(state, final=True)
    publish_ssh(loaded[0].decode(), loaded[1], state)
    for old, new in state['units']:
        if old.endswith('.mount'):
            import om_browser_download_cap as cap
            om_manage.atomic(UNITS / new, cap.mount_unit_text(), 0o644)
            om_manage.atomic(cap.UDEV_RULE_PATH, cap.udev_rule_text(), 0o644)
            for drop in cap.DROPIN_PATHS:
                drop.parent.mkdir(mode=0o755, exist_ok=True)
                checked_dir(drop.parent)
                om_manage.atomic(drop, cap.dropin_text(), 0o644)
    for filename in state['originals']:
        path = Path(filename)
        current = relocated(path, state['moves'])
        dest = Path(managed_name(filename))
        if (current != dest or path.name in dict(state['units'])) and exists(current):
            require(not current.is_symlink() and current.is_file(), f'Unexpected original file: {current}')
            mutate(current, current.lstat(), state=state)
    if 'alias' in state and LINK.is_symlink() and os.readlink(LINK) == state['alias']:
        require(os.readlink(LINK) == state['alias'], 'Command alias changed.')
        mutate(LINK, LINK.lstat())
    run('systemctl', 'daemon-reload')


def reconcile_hermes():
    import om_hermes
    import om_hermes_paths as hp
    check_staging()
    if exists(Path('/opt/om-hermes/current')):
        om_hermes.prepare_start()
    else:
        om_hermes.write_managed(om_hermes.ensure_settings(), hp.read_admin_state())


def create_workspace_link(fd, path, info):
    from om_hermes_state import AUTHORITY
    os.symlink(AUTHORITY, path.name, dir_fd=fd)
    os.chown(path.name, info.st_uid, info.st_gid, dir_fd=fd, follow_symlinks=False)
    os.fsync(fd)
    new = os.lstat(path.name, dir_fd=fd)
    require(os.readlink(path.name, dir_fd=fd) == str(AUTHORITY) and (new.st_uid, new.st_gid) ==
            (info.st_uid, info.st_gid), f'Failed to verify {path}')

def workspace_link(state, carry=False):
    path = Path(HERMES_TREES[0]) / 'workspace/AGENTS.md'
    if not carry and not return_entry(path, state):
        return
    path = relocated(path, state['moves']) if carry else path
    with contextlib.ExitStack() as stack:
        fd = open_parent(path, state)
        stack.callback(os.close, fd)
        info = os.lstat(path.name, dir_fd=fd)
        target = os.readlink(path.name, dir_fd=fd) if stat.S_ISLNK(info.st_mode) else None
        link = [target, info.st_uid, info.st_gid, *move_agents.stat_key(info)]
        if not carry:
            return link if target in ('/etc/ce-dev/AGENTS.md', '/etc/ce-devbox/AGENTS.md') else None
        require(link == state['workspace'], f'Changed workspace link: {path}')
        require(om_kit._owned(NEW / path.name, False), f'Missing or unsafe rules: {NEW / path.name}')
        print(f'Updating {path} from {target}', flush=True)
        mutate(path, info, fd=fd)
        create_workspace_link(fd, path, info)

def browser_rest(state, *, new_layout=False, check_marker=True, refuse=False):
    import om_browser_launch as browser
    old_data = Path(state['home']) / '.local/share/ce-browser' if state.get('home') else None
    if not old_data or not any(row[0] == str(old_data) for row in state.get('moves', ())): return old_data and print('Browser check: no browser profile found (never ran).', flush=True)
    data = old_data.with_name('om-browser') if new_layout else old_data; profile, rollback = data / 'profiles' / state['owner'], data / 'rollback'
    last_v, marker_p, bad, issues = profile / 'Last Version', profile / browser.MARKER, lambda p: os.path.lexists(p) and not stat.S_ISDIR(p.lstat().st_mode), []
    def read_text(p):
        try: raw = move_agents.read(p, state['uid'])[1]; return None if raw is None else (raw, raw.decode('utf-8'))
        except (OSError, ValueError, UnicodeDecodeError): return None
    if not os.path.lexists(data) or bad(data) or bad(profile.parent) or bad(profile) or bad(profile / 'Default'): issues.append(f'Unsafe or missing browser directory: {data}')
    else:
        try: rb = None if bad(rollback) else (sorted(os.listdir(rollback)) if os.path.lexists(rollback) else [])
        except OSError: rb = None
        if rb is None: issues.append(f'Browser rollback folder is unsafe or unreadable: {rollback}')
        elif not rb and not any(os.path.lexists(p) for p in (profile / 'Default/Preferences', last_v, marker_p)): return print('Browser check: no browser profile found (never ran).', flush=True)
        elif partials := [n for n in rb if n.startswith('.partial')]: issues.append(f'Browser rollback folder has .partial entries ({", ".join(partials[:3])}): {rollback}')
        got_lv = read_text(last_v); m_ver = browser.VERSION.fullmatch(got_lv[1].strip()) if got_lv and len(got_lv[0]) <= 64 else None
        try:
            if m_ver is None: issues.append(f'Browser Last Version is missing or unreadable: {last_v}')
            elif (inst := browser.chromium_version()) != tuple(int(x) for x in m_ver.groups()): issues.append(f'Installed Chromium ({browser.version_text(inst)}) differs from Last Version ({m_ver.group(0)})')
        except (browser.Refusal, OSError, ValueError) as exc: issues.append(f'Installed Chromium version is unreadable ({exc})')
        if check_marker:
            got_m = read_text(marker_p)
            try: meta = store._decode_strict_json(got_m[0]) if got_m else None
            except ValueError: meta = None
            if not (isinstance(meta, dict) and meta.get('schema') == 1 and meta.get('kind') == 'ce-browser-profile' and meta.get('profile') == state['owner']): issues.append(f'Browser profile marker is missing or invalid: {marker_p}')
            else:
                if len(got_m[1]) > 4096: issues.append(f'Browser profile marker exceeds 4096 characters: {marker_p}')
                if 'restore_generation' in meta: issues.append(f'Browser profile marker has restore_generation: {marker_p}')
    if issues and refuse: raise ValueError('Browser check refused:\n' + '\n'.join(issues))
    return issues or None
def browser_hold(state, *, new_layout=False):
    unit = 'om-browser.service' if new_layout else 'ce-browser.service'
    try: issues = list(browser_rest(state, new_layout=new_layout) or ())
    except Exception as exc: issues = [f'Browser check failed unexpectedly ({type(exc).__name__}: {exc})']
    if not new_layout and state.get('browser_hold_back'): issues.append(state['browser_hold_back'])
    if not issues: return None
    known = {u for pair in state.get('units', ()) for u in pair} | set(state.get('enabled', ())) | set(state.get('active', ()))
    if exists(UNITS / unit) or unit in known:
        try: control('disable', [unit])
        except Exception as exc: raise ValueError(f'Could not disable {unit} before lifting start guards ({exc}); guards left in place. Fix the cause and repeat {"--back" if not new_layout else "recovery (--back)"}.') from None
    msg = f'Browser check warning before start — browser left off and disabled ({unit}): {"; ".join(issues)}. Hand-made browser copy: /var/lib/os-move/browser-before-*. Next step: leave the browser off (sudo omctl host browser stop apply) and mail the lead. Once it fits, switch it on again with: sudo systemctl enable {unit} && sudo omctl host browser start apply'
    print(msg, file=sys.stderr, flush=True); return msg
def browser_folders(state, *, undo=False, inspect_only=False):
    """Validate before access. Write only on the stopped original tree, either way."""
    import om_browser_launch as browser
    home = Path(state['home'])
    data = home / '.local/share/ce-browser'
    pair = next((row for row in state.get('moves', ()) if row[0] == str(data)), None)
    if inspect_only and not pair:
        return
    profile = data / 'profiles' / state['owner']
    path = profile / 'Default/Preferences'
    step = 'back-browser-folders' if undo else 'browser-folders'
    if not inspect_only:
        root = return_entry(data, state)
        require(pair and root and _same_entry((root.st_dev, root.st_ino), *pair[2:], data.parent.stat().st_dev,
                                              state['boot'] != boot_id()), f'Changed browser data directory: {data}')
        check_writers([profile], forward=not undo)

    def parent_fd(entry):
        return open_parent(entry, state)

    def stage(temp, info, digest):
        state['profile_temp'] = [str(temp), info.st_dev, info.st_ino, digest]
        save(state, step, 'pending')

    def keep(src, dst):
        check_writers([src])
        move_aside(src, dst.name, state['aside'], state=state, folder=home)

    if undo and 'profile_temp' in state:
        move_agents.resume_temp({'agent_temp': state['profile_temp']}, home, keep, parent_fd)
        state.pop('profile_temp')
    if undo: state.pop('browser_hold_back', None)
    odd, reading_pref = [], False
    try:
        if not return_entry(path, state):
            return
        _, marker = move_agents.read(profile / browser.MARKER, state['uid'])
        meta = store._decode_strict_json(marker or b'{}')
        require(isinstance(meta, dict) and meta.get('kind') == 'ce-browser-profile' and
                meta.get('schema') == 1 and meta.get('profile') == state['owner'], 'Unrecognized profile')
        reading_pref = True
        info, raw = move_agents.read(path, state['uid'])
        require(info, 'Preferences disappeared')
        changed = browser.download_preferences(raw, home / 'Downloads/om-browser', undo=undo, odd=odd)
        if undo and len(changed) > om_manage.MAX_MANAGED_BYTES: raise ValueError('written Preferences too large')
    except (ValueError, OSError, RecursionError) as exc:
        if undo:
            state['browser_hold_back'] = 'Chromium Preferences left unchanged on return'
            print(f'Left {path} unchanged — check the download and Save As folders before using Chromium.', file=sys.stderr); return
        raise ValueError(f'Chromium Preferences exceeds 1 MiB limit: {path}' if reading_pref and 'exceeds maximum inspectable size' in str(exc) else f'Unsafe or unreadable Chromium settings: {path}') from None
    if not undo:
        require(len(raw) <= browser.MAX_PREFERENCES_BYTES and len(changed) <= browser.MAX_PREFERENCES_BYTES, f'Chromium Preferences {"written result " if len(raw) <= browser.MAX_PREFERENCES_BYTES else ""}exceeds 1 MiB limit: {path}')
        require(not odd, f'Chromium Preferences folder is not in plain normal form ({", ".join(odd)}): {path}')
    elif odd:
        state['browser_hold_back'] = f'odd browser download folder ({", ".join(odd)}) left unchanged on return'; print(f'Left odd folder ({", ".join(odd)}) unchanged in {path} — check the download and Save As folders before using Chromium.', file=sys.stderr, flush=True)
    if inspect_only or changed == raw:
        return
    move_agents.write(path, info, raw, changed, on_temp=stage, parent_fd=parent_fd)
    state.pop('profile_temp', None)
    require(move_agents.read(path, state['uid'])[1] == changed, f'Chromium settings changed: {path}')

def forward(state, proof):
    require('stop' not in state.get('attempted', ()),
            'Move already stopped services; run --back first, then start fresh.')
    # Recheck after dispatch and after the fresh-login pause.
    check_orca_processes()
    check_serve()
    if state.get('home'):
        browser_folders(state, inspect_only=True)
        check_download(state)
        if 'workspace' in state:
            require(workspace_link(state) == state['workspace'], f'Changed link: {HERMES_TREES[0]}/workspace/AGENTS.md')
    if 'access' not in state['done'] and state.get('home'):
        move_agents.check_before_access(state)
        check_staging(state['home'])
        if 'ledger' in state:
            live = managed_json(Path(LEDGER))
            for name in HERMES_FILES:
                info, raw = om_manage.read_regular_stable(name, require_single_link=True)
                require(bool(info) == (name in state['originals']) and live.get(name) == state['ledger'].get(name)
                        and (not info or hashlib.sha256(raw).hexdigest() == live.get(name)),
                        f'Changed managed Hermes file or inventory: {name}')
        check_return_parents(state)
        check_retirements()
        fmt_errs = check_stored_formats(state['home'])
        require(not fmt_errs, 'Stored format precheck failed:\n' + '\n'.join(fmt_errs))
        set_errs = check_settings_paths(state['home'])
        require(not set_errs, 'Settings path precheck failed:\n' + '\n'.join(set_errs))
    once(state, 'access', lambda: access(state))
    if 'login' not in state['done']:
        print('Use a new SSH connection and run the same command with --prove-access.')
        return
    if 'files' not in state['done']:
        require(not state.get('boot') or boot_id() == state['boot'],
                'Host rebooted before move started. Return with --back.')
        pid, start = state['original_login']
        try:
            current_start = (PROC / str(pid) / 'stat').read_text().rsplit(')', 1)[1].split()[19]
        except (FileNotFoundError, ProcessLookupError, IndexError):
            current_start = None
        require(current_start == start, 'Original SSH connection lost. Return with --back.')
    net_errs = check_hermes_build_network()
    require(not net_errs, 'Hermes build network precheck failed:\n' + '\n'.join(net_errs))
    browser_rest(state, refuse=True)
    # Through creators-off, any failure automatically restores even a partially retired set.
    try:
        once(state, 'stop', lambda: quiesce(state))
        browser_rest(state, refuse=True)
        op_errs = check_open_ops()
        require(not op_errs, 'Open admin operation blocks move:\n' + '\n'.join(op_errs))
        once(state, 'backup', lambda: backup(state))
        once(state, 'creators-off', lambda: retire_creators(state))
    except Exception as exc:
        try:
            back(state, automatic=True)
        except Exception as back_exc:
            print(f'Automatic undo after early failure also failed ({back_exc}); run --back.',
                  file=sys.stderr, flush=True)
        raise exc
    try:
        if any(row[0] == str(Path(state['home']) / '.local/share/ce-browser') for row in state['moves']):
            once(state, 'browser-folders', lambda: browser_folders(state))
        if state.get('agent_fields'):
            once(state, 'agents', lambda: move_agents.main(state, 'forward', checkpoint=save,
                 check=lambda folder, info: check_folder(folder, info, state)))
        for kind, old, new, number in state['accounts']:
            once(state, kind + ':' + old, lambda: account_move(kind, old, new, number))
        for a, b, *identity in state['moves']:
            if identity:
                once(state, 'move:' + a, lambda: rename(Path(a), Path(b), *identity, state=state))
        if 'phone_store' in state and len(state['phone_store']) == 5:
            _, om_store, saved_store, dev, ino = state['phone_store']
            once(state, 'phone-store', lambda: rename(Path(om_store), Path(saved_store), dev, ino))
        om_settings.load(NEW / 'settings.toml', check_machine=True)
        for folder, old, new in state['branches']:
            once(state, 'branch:' + folder, lambda: branch(state, folder, old, new))
        for source in state['edits']:
            once(state, 'edit:' + source, lambda: edit(state, source))
        once(state, 'files', lambda: prepare_files(state))
        require(state['approved'] == today(), 'Renew owner approval before installing.')
        if 'download_mount' in state:
            checked_dir(Path(state['download_mount'][1]), state)
            once(state, 'mount', lambda: control('start', [u for u in dict(state['units']).values() if u.endswith('.mount')]))
            require(os.path.ismount(state['download_mount'][1]), 'New Downloads mount missing.')
        once(state, 'install', lambda: install(proof))
        if state.get('workspace'):
            once(state, 'workspace', lambda: workspace_link(state, carry=True))
        start_guard(state, 'services')
        service_barrier(True)
        check_window(NEW)
        if exists(Path('/etc/hermes/config.yaml')) and account('user', 'om-hermes') is not None:
            once(state, 'hermes-config', reconcile_hermes)
        if state.get('agent_fields'):
            once(state, 'agent-readback', lambda: move_agents.main(state, 'installed'))
        once(state, 'records-verify', lambda: require(records(state['home'], DATA) == state['records'],
                                                      'Saved record count or content changed.'))
        units = dict(state['units'])
        browser_warn = browser_hold(state, new_layout=True)
        once(state, 'enable', lambda: _enable_with_kept([units[u] for u in state['enabled'] if not (browser_warn and units[u] == 'om-browser.service')], state.get('keep_enabled', ())))
        to_start = [units[u] for u in state['active']]
        if 'om-hermes.service' in to_start and not exists(Path('/opt/om-hermes/current')):
            to_start.remove('om-hermes.service')
            state['hermes_deferred'] = True
            print('Hermes: not started, rebuild owed', file=sys.stderr, flush=True)
        if 'guard' in state:
            import om_inventory
            requested = [u for u in om_inventory.SERVICES['dev'] if u.startswith('om-')]
            for u in ('om-secrets-relay.socket', 'om-browser-cert-window.service'):
                if run('systemctl', 'is-enabled', '--quiet', u, status=True) == 0:
                    requested.append(u)
            to_start.extend(u for u in requested if u not in to_start)
        once(state, 'start', lambda: lift_and_start(state, [u for u in to_start if not (browser_warn and u == 'om-browser.service')]))
    except Exception:
        step = (state.get('last') or ['forward'])[0]
        print(f'Move stopped at {step} (log: {BASE / "steps.log"}); run --back only.',
              file=sys.stderr, flush=True)
        raise
    save(state, 'forward', 'done')
    if state.get('hermes_deferred'):
        print('Hermes: not started, rebuild owed', flush=True)
    if browser_warn: print('Summary: ' + browser_warn, flush=True)


def git(state, folder, *args):
    return run('runuser', '-u', state['owner'], '--', 'git', '-C', folder, *args, read=True).strip()


def process_name(entry):
    try:
        return ' '.join((entry / 'comm').read_text(errors='replace').split()) or '?'
    except OSError:
        return '?'

def _terminal_processes(proc):
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / 'environ').read_bytes()
        except OSError as exc:
            if isinstance(exc, (FileNotFoundError, ProcessLookupError)) or exc.errno in (errno.ENOENT, errno.ESRCH):
                continue
            raise ValueError(f'Cannot inspect process environment: {entry.name} ({process_name(entry)}, '
                             f'{errno.errorcode.get(exc.errno, exc.errno)})') from None
        for item in raw.split(b'\0'):
            if item.startswith(b'ORCA_TERMINAL_HANDLE='):
                yield int(entry.name), item.split(b'=', 1)[1].decode('utf-8', 'surrogateescape')

def proc_terminals():
    return {handle for _, handle in _terminal_processes(PROC)}

def check_orca_processes(*, undo=False):
    """KillMode=process can leave children behind even when the unit is inactive."""
    import om_orca_proc as procs
    group = procs._service().get('ControlGroup')
    require(group == '' or (isinstance(group, str) and group.startswith('/') and
            group.endswith('/orca-serve.service') and '..' not in group.split('/')),
            'Cannot verify orca-serve.service ControlGroup.')
    # PID 1 can drop ControlGroup after stop. Check both installed slice names
    # across the rename as well as any group still reported by the service.
    groups = {f'/{prefix}.slice/{prefix}-workloads.slice/orca-serve.service' for prefix in ('ce', 'om')}
    if group:
        groups.add(group)
    require((procs.CGROUP / 'cgroup.controllers').is_file(), 'Cannot verify Orca cgroup hierarchy.')
    inside = set()
    for name in groups:
        inside.update(procs.cgroup_pids(name))

    def describe(pids):
        programs = set()
        for pid in pids:
            program = process_name(procs.PROC / str(pid))
            programs.add(program if program != '?' else f'pid {pid}')
        return f'{len(pids)} Orca processes ({", ".join(sorted(programs))})'

    try:
        outside = {pid for pid, _ in _terminal_processes(procs.PROC)} - inside
    except (OSError, ValueError) as exc:
        if not undo:
            raise
        print(f'Cannot check terminal handles outside the Orca group: {exc}', file=sys.stderr, flush=True)
        outside = set()
    if undo and outside:
        print(describe(outside) + ' outside the service group. Checking open writers separately.',
              file=sys.stderr, flush=True)
    remaining = inside if undo else inside | outside
    if remaining:
        step = 'WAY BACK' if undo else 'line 1'
        raise ValueError(describe(remaining) + ' remain. Follow the approved DRAINED shutdown on the day page, '
                         + step + ', then retry.')

def orca_terminals(state):
    raw = run('runuser', '-u', state['owner'], '--', '/usr/bin/env', '-i',
              'HOME=' + state['home'], 'PATH=/usr/local/bin:/usr/bin', 'LANG=C.UTF-8',
              '/usr/local/bin/orca', 'terminal', 'list', '--environment', 'local', '--limit', '1000', '--json',
              read=True)
    reply = json.loads(raw)
    result = reply.get('result') if isinstance(reply, dict) and reply.get('ok') is True else None
    rows = result.get('terminals') if isinstance(result, dict) else None
    require(isinstance(rows, list) and result.get('truncated') is False and result.get('nextCursor') is None
            and type(result.get('totalCount')) is int and result['totalCount'] == len(rows),
            'Orca terminal list is incomplete or truncated.')
    handles = {row.get('handle') for row in rows if isinstance(row, dict)}
    require(all(isinstance(h, str) and h for h in handles) and len(handles) == len(rows),
            'Orca terminal list contains a malformed row.')
    return handles


def role_plan(state, check=require):
    state['branches'] = []
    state['records_without_folder'] = []
    live_procs = orca_handles = None

    def need(ok, reason):
        if not ok:
            check(False, reason)
        return ok

    for path in listing(ROLES, '*.json'):
        if not need(om_kit._owned(path, False), f'Untrusted role record: {path.name}'):
            continue
        try:
            seat = json.loads(path.read_bytes())
        except (OSError, ValueError) as exc:
            check(False, f'Unreadable role record {path.name}: {exc}')
            continue
        if seat.get('role') == 'lead':
            project = seat.get('project')
            if not need(isinstance(project, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', project),
                        f'Invalid seat project: {path.name}'):
                continue
            if not need(path.name == f'lead-{project}.json', f'Lead record name and project disagree: {path}'):
                continue
            folder = Path(state['home']) / 'worktrees' / project / 'lead'
            old, new = 'orca/ce-lead', ('os/lead' if project == 'os' else 'os/' + project + '-lead')
            if not need(seat.get('worktree') == str(folder) and folder.resolve() == folder,
                        f'Unexpected lead path: {project}'):
                continue
            if not exists(folder):
                if not need(seat.get('state') in ('parked', 'retired', 'unstarted')
                            and not seat.get('pending') and seat.get('branch') == old,
                            f'Unproved missing lead folder: {project}'):
                    continue
                handle = seat.get('terminal')
                if handle:
                    if not need(isinstance(handle, str), f'Unproved missing lead folder: {project}'):
                        continue
                    try:
                        if live_procs is None:
                            live_procs = proc_terminals()
                        if not need(handle not in live_procs, f'Unproved missing lead folder (live process): {project}'):
                            continue
                        if orca_handles is None:
                            orca_handles = set() if unit_active('orca-serve.service') == 'inactive' else orca_terminals(state)
                        if not need(handle not in orca_handles, f'Unproved missing lead folder (live Orca terminal): {project}'):
                            continue
                    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
                        check(False, f'Cannot verify Orca terminals: {exc}')
                        continue
                state['records_without_folder'].append(project)
                state['edits'].append(str(path))
                continue
            try:
                cur_branch = git(state, folder, 'branch', '--show-current')
                existing_new = git(state, folder, 'branch', '--list', new)
            except (OSError, subprocess.CalledProcessError) as exc:
                check(False, f'Cannot inspect lead git branch ({project}): {exc}')
                continue
            if not need(seat.get('branch') == old == cur_branch, f'Unexpected lead branch: {project}'):
                continue
            if not need(not existing_new, f'Lead branch already exists: {project}'):
                continue
            state['branches'].append([str(folder), old, new])
        state['edits'].append(str(path))
    cfg_path = OLD / 'config.json'
    if exists(cfg_path):
        if need(om_kit._owned(cfg_path, False), 'Unsafe config.json.'):
            try:
                cfg = json.loads(cfg_path.read_bytes())
                profiles = cfg.get('writable_profiles', [])
            except (OSError, ValueError, AttributeError) as exc:
                check(False, f'Unreadable config.json: {exc}')
                profiles = None
            if profiles is not None and need(isinstance(profiles, list) and all(isinstance(p, str) for p in profiles),
                                             'Invalid writable_profiles in /etc/ce-dev/config.json.'):
                for entry in profiles:
                    if entry not in WRITABLE_MAP and entry not in WRITABLE_KEEP and re.search(r'(?:^|/)ce[-_]', entry):
                        check(False, f'Unrecognized legacy writable_profiles entry in /etc/ce-dev/config.json: {entry}')
                state['edits'].append(str(cfg_path))
    for path in (OLD / 'browser.json', OLD / 'browser-download-cap.json',
                 Path('/home/ce-hermes/.hermes/cron/jobs.json')):
        if exists(path):
            state['edits'].append(str(path))
    for path in listing(Path('/etc/ce-edge/door.d'), '*.json'):
        if not need(om_kit._owned(path, False), f'Unexpected door entry: {path.name}'):
            continue
        if '/run/ce-browser-api/ui-tls.sock' in path.read_text():
            state['edits'].append(str(path))

def branch(state, folder, old, new):
    current = git(state, folder, 'branch', '--show-current')
    if current != new:
        require(current == old, 'Unexpected current lead branch.')
        checked_dir(Path(folder), state)
        git(state, folder, 'branch', '-m', old, new)
    require(git(state, folder, 'branch', '--show-current') == new, 'Lead branch readback failed.')

def edit(state, source):
    """Change known settings fields only. No substitution in arbitrary saved text."""
    path = relocated(Path(source), state['moves'])
    info, raw = om_manage.read_regular_stable(path, require_single_link=True)
    require(info is not None and path.resolve() == path, 'Missing or unsafe settings file.')
    data = json.loads(raw)
    if path.parent.name == 'roles':
        if path.name.startswith('lead-') or data.get('role') == 'lead':
            require(data.get('role') == 'lead' and path.name == f"lead-{data.get('project')}.json",
                    f'Lead record name and project disagree: {path}')
        for folder, old, new in state['branches']:
            if data.get('worktree') == folder:
                require(data['branch'] in (old, new), 'Role branch changed.')
                data['branch'] = new
        for key in ('worktree', 'cwd', 'path'):
            if isinstance(data.get(key), str) and 'ce-dev-analysts' not in data[key]:
                for a, b, *_ in state['moves']:
                    if data[key] == a or data[key].startswith(a + '/'):
                        data[key] = b + data[key][len(a):]
    elif path.name == 'config.json':
        if isinstance(data.get('writable_profiles'), list):
            data['writable_profiles'] = list(dict.fromkeys(WRITABLE_MAP.get(p, p) for p in data['writable_profiles']))
    elif path.name == 'browser.json':
        if data.get('native_host'):
            from om_browser_native import NAME
            data['native_host'] = NAME
        if data.get('extension'):
            data['extension'] = managed_name(data['extension'])
    elif path.name == 'browser-download-cap.json':
        import om_browser_download_cap as cap
        data.update(kind='om-browser-download-cap', mountpoint=str(cap.MOUNTPOINT), image_path=str(cap.IMAGE_PATH),
                    mount_unit=cap.MOUNT_UNIT)
    elif path.name == 'jobs.json':
        for job in data if isinstance(data, list) else data['jobs']:
            if job.get('name') in ('OS OM 09:00', 'OS OM 21:00') and job.get('script') == 'ce-om-digest.py':
                job.update(name='Daily digest ' + job['name'][-5:], script='om-digest.py')
    elif path.parent.name == 'door.d':
        data = json.loads(raw.replace(b'/run/ce-browser-api/ui-tls.sock', b'/run/om-browser-api/ui-tls.sock'))
    before = json.loads(raw)
    text = json.dumps(data, indent=2) + '\n' if data != before else raw.decode()
    if path.parent.name == 'roles':
        keys = ('role', 'project', 'branch', 'worktree', 'cwd', 'path')
        state.setdefault('fields', {})[source] = {k: [before.get(k), data.get(k)] for k in keys}
    elif path.name != 'jobs.json':
        state.setdefault('settings', {})[source] = hashlib.sha256(text.encode()).hexdigest()
    save(state, 'edit:' + source, 'planned')
    if data != before:
        checked_dir(path.parent, state)
        om_manage.atomic(path, text, stat.S_IMODE(info.st_mode), owner=(info.st_uid, info.st_gid))
        om_manage._sync_parent(path)

def reverse_edits(state):
    def warn(name):
        print(f'Left record as it is: {name}. Start Orca. The lead must check this seat afterwards.', file=sys.stderr, flush=True)
    def reverse(source, fields):
        path = relocated(Path(source), state['moves'])
        if fields is None:
            _, raw = om_manage.read_regular_stable(path, require_single_link=True)
            if raw is not None and hashlib.sha256(raw).hexdigest() != state['settings'][source]:
                move_aside(path, f'.os-return-{path.name}-{time.time_ns()}', state['aside'], state=state)
            return
        if not exists(path):
            return warn(source)
        require(om_kit._owned(path, False), f'Untrusted role record: {path}')
        row = store.read_json(path, strict=True)
        if any(row.get(k) not in pair for k, pair in fields.items()):
            return warn(source)
        changes = {k: old for k, (old, new) in fields.items() if old != new and row.get(k) == new}
        if changes:
            checked_dir(path.parent)
            store.write_atomic(path, store.canonical({**row, **changes}))
    roles, admin = state.get('fields', {}), DATA / 'admin'
    scan = 'fields' in state or 'install' in state['reversing'] and 'creators' in state
    if scan and any(b == str(DATA) for a, b, *_ in state['moves']):
        scan = DATA in return_plan(state, set(state['reversing']))[0]
    scan = scan and exists(admin)
    if scan:
        checked_dir(admin)
    with store.Store(admin).lock() if scan else contextlib.nullcontext():
        if scan:
            for p in listing(admin / 'roles', '*.json'):
                if str(ROLES / p.name) not in roles:
                    warn(ROLES / p.name)
        for source in (*roles, *state.get('settings', {})):
            once(state, 'back-edit:' + source, lambda: reverse(source, roles.get(source)))

def needs_restore(state, attempted):
    return bool({'files', 'install'} & attempted or any(s.startswith('edit:') for s in attempted)
                or ('creators-off' in attempted and state.get('creators', [{}])[0]))

LEDGER = '/var/lib/ce-dev/install-files.json'
HERMES_TREES = ('/home/ce-hermes', '/var/lib/ce-dev/hermes')
HERMES_FILES = ('/etc/hermes/config.yaml', '/etc/hermes/.env')

def restore_members(archive, roots, trees):
    """Check individual requests even if a later install would select their whole tree."""
    entries, types = {}, {}
    prefixes = tuple(folder + '/' for folder in trees)
    with tarfile.open(archive, 'r:') as tf:
        for member in tf:
            name = '/' + member.name
            if name not in roots and not name.startswith(prefixes):
                continue
            require(name not in types and not any(c in ('', '.', '..') for c in member.name.split('/')),
                    f'Ambiguous backup member: {name}')
            require(not any(k.startswith('SCHILY.xattr.') and not k.startswith('SCHILY.xattr.user.')
                            for k in member.pax_headers), f'Unsupported backup attributes: {name}')
            types[name] = member.isdir()
            if name in trees:
                require(member.isdir(), f'Expected backup folder: {name}')
                entries[name] = member
            elif name in roots:
                require(member.isfile(), f'Expected regular backup file: {name}')
                with tf.extractfile(member) as stream:
                    digest = hashlib.file_digest(stream, 'sha256').hexdigest()
                entries[name] = (member.uid, member.gid, member.mode, digest, bool(
                    any(k.startswith(('SCHILY.acl.', 'SCHILY.xattr.')) for k in member.pax_headers)))
            else:
                require(member.isdir() or member.isfile() or member.issym(), f'Unsafe backup member: {name}')
    for name in types:
        if name.startswith(prefixes):
            require(types.get(name.rpartition('/')[0]), f'Unsafe backup parent: {name}')
    missing = set(roots) - entries.keys()
    require(not missing, 'Missing backup members: ' + ', '.join(sorted(missing)))
    return entries

def restore_set(state, attempted=None):
    """At backup take the union of all later selections, before collapsing descendants."""
    all_steps = attempted is None
    files = set(state.get('creators', [{}])[0])
    if all_steps or {'files', 'install'} & attempted or 'creators-off' not in attempted:
        files.update([*state.get('originals', ()), LEDGER])
    files.update(p for p in state.get('edits', ()) if all_steps or 'edit:' + p in attempted)
    files = {p for p in files if not (ROLES.is_relative_to(p) or Path(p).is_relative_to(ROLES))}
    if all_steps or {'install', 'hermes-config'} & attempted:
        files.update(state.get('hermes_backup', ()))
    if all_steps or 'install' in attempted:
        files.update(state.get('release_state', ()))
    return files, set(HERMES_TREES).intersection(files)

def return_entry(path, state):
    """Inspect only through a real parent, even after the root move is marked done."""
    with contextlib.suppress(FileNotFoundError), contextlib.ExitStack() as stack:
        fd = open_parent(path, state)
        stack.callback(os.close, fd)
        return os.lstat(path.name, dir_fd=fd)

def check_return_parents(state):
    files, _ = restore_set(state)
    files.update(state.get('edits', ()))
    files.update(str(Path(state['home']) / rel) for rel in state.get('agent_fields', ()))
    files.update(str(Path(folder) / '.git') for folder, *_ in state.get('branches', ()))
    dirs = [old for old, *_ in state.get('moves', ())]
    dirs.extend(('/home/ce-dev-phone/data', '/home/ce-dev-phone/store', '/run/ce-browser/X11', '/run/ce-browser/runtime'))
    dirs.extend(old + '/om-refresh' for old, new, *_ in state.get('moves', ()) if new == '/run/om-admin')
    for name in dirs:
        mounted = name in state.get('download_mount', ()) and os.path.ismount(name)
        return_entry(Path(name) if mounted else Path(name) / 'entry', state)
    parents = set()
    for name in sorted(files.union(RELEASE_STATE, HERMES_TREES, HERMES_FILES, (str(BIN), str(LINK)))):
        path = Path(name)
        return_entry(path, state)
        if exists(path.parent):
            parents.add(str(path.parent))
    state['return_parents'] = sorted(parents)

def park_return(state, path, info, prefix='.os-return-'):
    require(not os.path.ismount(path), f'Mounted return target: {path}')
    home = Path(state['home'])
    folder = None
    if prefix == '.os-return-':
        if path.is_relative_to(home):
            folder = home
        elif path.is_relative_to('/etc') and path.parent.name in (
                'profile.d', 'environment.d', 'cron.d', 'logrotate.d', 'bash_completion.d'):
            folder = Path('/etc')
    move_aside(path, prefix + str(time.time_ns()), state.setdefault('aside', []),
               state=state, info=info, folder=folder)

def preserve_restore(state, path, info, expected):
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > om_manage.MAX_MANAGED_BYTES
            or os.listxattr(path, follow_symlinks=False)):
        park_return(state, path, info)
        return True
    current, raw = om_manage.read_regular_stable(path, require_single_link=True)
    require(current and move_agents.stat_key(current) == move_agents.stat_key(info), f'Changing file: {path}')
    digest = hashlib.sha256(raw).hexdigest()
    attrs = (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode), digest)
    if (*attrs, False) == expected:
        return False
    copy = BASE / ('return-copy-' + digest)
    keep_copy(copy, raw, f'{path} saved at')
    row = [str(path), str(copy), *attrs]
    copies = state.setdefault('return_copies', [])
    if row not in copies:
        copies.append(row)
        save(state, 'back-restore', 'pending')
    return True

def sync_restore(path):
    def sync(parent, name):
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    def failed(exc):
        raise exc
    if stat.S_ISDIR(path.lstat().st_mode):
        for _, dirs, files, fd in os.fwalk(path, topdown=False, onerror=failed):
            for name in files:
                if stat.S_ISREG(os.lstat(name, dir_fd=fd).st_mode):
                    sync(fd, name)
            os.fsync(fd)
    else:
        sync(None, path)
    om_manage._sync_parent(path)

def restore(state):
    archive = BASE / 'before.tar'
    with archive.open('rb') as stream:
        require(hashlib.file_digest(stream, 'sha256').hexdigest() == state['backup'], 'Backup changed.')
    attempted = set(state.get('reversing', ()))
    files, trees = restore_set(state, attempted)
    roots = archive_roots(files)
    members = restore_members(archive, roots, trees)
    absent = set(RELEASE_STATE) - set(state.get('release_state', ())) if 'install' in attempted else set()
    links = [(path, state[key]) for path, key in ((BIN, 'entry'), (LINK, 'alias')) if key in state]
    paths = [*(Path(p) for p in [*roots, *absent]), *(p for p, _ in links)]
    check_writers(paths)
    prior = {path: return_entry(path, state) for path in paths}
    extract = []
    for name in roots:
        path = Path(name)
        info = prior[path]
        if name in trees:
            parked = state.setdefault('parked', [])
            if name not in parked:
                if info:
                    park_return(state, path, info, '.os-return-hermes-state-')
                parked.append(name)
                save(state, 'back-park:' + name, 'done')
            elif info:
                park_return(state, path, info, '.os-return-partial-')
        elif info and not preserve_restore(state, path, info, members[name]):
            continue
        extract.append(name)
    for name in sorted(absent):
        path = Path(name)
        if prior[path]:
            park_return(state, path, prior[path])
    if extract:
        check_writers(paths)
        for name in extract:
            path = Path(name)
            current = return_entry(path, state)
            if str(path.parent) in state.get('return_parents', ()):
                require(exists(path.parent), f'Missing shared return parent: {path.parent}')
            if current:
                require(name not in trees and prior[path] and move_agents.stat_key(current) ==
                        move_agents.stat_key(prior[path]), f'Changing restore destination: {path}')
        run('tar', '--acls', '--xattrs', '--numeric-owner', '-xpf', archive, '-C', '/', '--',
            *(n.lstrip('/') for n in extract))
    for name in roots:
        path = Path(name)
        if exists(path):
            sync_restore(path)
    for path, target in links:
        info = return_entry(path, state)
        if info and stat.S_ISLNK(info.st_mode) and os.readlink(path) == target:
            om_manage._sync_parent(path)
            continue
        if info:
            park_return(state, path, info)
        parent = open_parent(path, state)
        try:
            os.symlink(target, path.name, dir_fd=parent)
            os.fsync(parent)
        finally:
            os.close(parent)
    expected = state['back_records'] if 'back_records' in state else state['records']
    require(records(state['home'], Path('/var/lib/ce-dev')) == expected, 'Saved records changed.')


def open_writers(roots):
    prefixes = tuple(str(r).rstrip('/') for r in roots if str(r) != str(BASE))
    if not prefixes:
        return []
    me, hits = str(os.getpid()), []
    for entry in PROC.iterdir():
        if not entry.name.isdigit() or entry.name == me:
            continue
        targets = []
        for kind, probe in (('cwd', entry / 'cwd'), ('exe', entry / 'exe')):
            with contextlib.suppress(FileNotFoundError, ProcessLookupError):
                targets.append((kind, os.readlink(probe)))
        with contextlib.suppress(FileNotFoundError, ProcessLookupError):
            for fd in (entry / 'fd').iterdir():
                with contextlib.suppress(FileNotFoundError, ProcessLookupError):
                    targets.append(('fd', os.readlink(fd)))
        for kind, tgt in targets:
            clean = tgt.removesuffix(' (deleted)')
            if any(clean == p or clean.startswith(p + '/') for p in prefixes):
                comm = process_name(entry)
                tag = f'{comm}, cwd' if kind == 'cwd' else comm
                hits.append(f'pid={entry.name} ({tag}) -> {clean}')
                break
    return hits


def rollback_units(state):
    return {new for _, new in (*state['units'], *unit_pairs(state['home'])) if '@.' not in new and not new.endswith('.mount')}

def return_plan(state, attempted, extra=()):
    """Resolve each mutation against the journal again, including an effect without its done write."""
    changed = bool({'files', 'install'} & attempted)
    cleanup = [*state.get('targets', ()), *extra] if changed else [b for a, b in state.get('access', ())]
    roots, watched, targets = {}, set(), {}
    reboot = bool(state.get('boot')) and state['boot'] != boot_id()
    for a, b, *ident in state['moves']:
        root = Path(b)
        roots[root] = None
        if ('move:' + a not in attempted or 'back-move:' + a in state['done'] or
                (reboot and _is_run_path(a)) or not exists(root)):
            continue
        info = root.lstat()
        if len(ident) != 2 or not _same_entry((info.st_dev, info.st_ino), *ident, root.parent.stat().st_dev, reboot):
            continue  # rename preflight handles missing proof and already returned roots
        roots[root] = info
        watched.update((root, Path(a)))
    displaced = {}
    if 'install' in attempted:
        displaced.update({Path('/usr/local/lib/om'): '.os-return-', Path('/opt/om-hermes'): '.os-return-hermes-'})
        for active in displaced:
            if exists(active):
                checked_dir(active)
    if changed:
        displaced.update({Path(p): f'.os-back-aside-{Path(p).name}-' for p in state.get('absent_targets', ())})
    for source, dest, *_ in state.get('aside', ()):
        if exists(Path(dest)):
            displaced.pop(Path(source), None)
    watched.update(displaced)
    if needs_restore(state, attempted) and 'back-restore' not in state['done']:
        watched.update(map(Path, state.get('hermes_backup', ())))
        watched.update(map(Path, state.get('originals', ())))
        for source in map(Path, state.get('edits', ())):
            watched.add(source)
            watched.add(relocated(source, state['moves']))
    for path in map(Path, cleanup):
        base = next((r for r in roots if path.is_relative_to(r)), None)
        if (base and not roots[base]) or any(path.is_relative_to(p) for p in displaced):
            continue
        if exists(path):
            info = path.lstat()
            require(om_kit._owned(path, False), f'Unsafe new configuration during reversal: {path}')
            if 'cleanup_ids' in state:
                require(state['cleanup_ids'].get(str(path)) == [info.st_ino, info.st_ctime_ns, path.parent.stat().st_ino],
                        f'Changed cleanup target: {path}')
            targets[path] = (info, (base, roots[base]) if base else None)
            watched.add(path)
    return watched, displaced, targets

def check_writers(paths, *, forward=False):
    writers = open_writers(list(paths))
    cwd = any(', cwd) -> ' in w for w in writers)
    hint = 'leave moved paths and wait for automatic return before retrying' if forward else 'stop them and retry --back'
    if cwd and not forward:
        hint = ('stop them, ' if any(', cwd) -> ' not in w for w in writers) else '') + 'change to / and run it again'
    require(not writers, f'Unknown writers open below moved paths ({hint}): ' + '; '.join(writers))


def back_preflight(state, attempted, *, automatic=False):
    if not automatic:
        check_orca_processes(undo=True)
    if state.get('restored'):
        return
    check_proof(state, undo=True)
    if not automatic:
        check_slices(True)
    errors = []
    done = set(state.get('done', ()))
    need_restore = needs_restore(state, attempted)
    if need_restore and 'back-restore' not in done:
        archive = BASE / 'before.tar'
        if not exists(archive):
            errors.append(f'Backup archive missing: {archive}')
        else:
            with archive.open('rb') as stream:
                if hashlib.file_digest(stream, 'sha256').hexdigest() != state.get('backup'):
                    errors.append(f'Backup archive digest mismatch: {archive}')
        for link, key in ((BIN, 'entry'), (LINK, 'alias')):
            if key in state:
                return_entry(link, state)
    boot_changed = bool(state.get('boot')) and boot_id() != state['boot']
    mounted_download = (state['download_mount'][1]
                        if 'download_mount' in state and os.path.ismount(state['download_mount'][1]) else None)
    check_moves = list(reversed(state['moves']))
    if 'phone-store' in attempted and 'back-phone-store' not in done and len(state.get('phone_store', ())) == 5:
        _, om_store, saved_store, dev, ino = state['phone_store']
        check_moves.insert(0, [om_store, saved_store, dev, ino])
    for a, b, *ident in check_moves:
        step_name = 'phone-store' if (len(state.get('phone_store', ())) == 5 and a == state['phone_store'][1]) else 'move:' + a
        done_name = 'back-phone-store' if step_name == 'phone-store' else 'back-move:' + a
        if step_name not in attempted or done_name in done or len(ident) != 2:
            continue
        if b == mounted_download or (boot_changed and _is_run_path(a)):
            continue  # mounted target verified after unmount; /run entries are void after a reboot
        try:
            rename(Path(b), Path(a), *ident, state=state, boot_changed=boot_changed, inspect_only=True)
        except (ValueError, OSError) as exc:
            errors.append(str(exc))
    for kind, old, new, number in reversed(state['accounts']):
        if kind + ':' + old not in attempted or 'back-' + kind + ':' + old in done:
            continue
        cur, tgt = account(kind, new), account(kind, old)
        if not ((cur is None and tgt == number) or (cur == number and tgt is None)):
            errors.append(f'Unexpected {kind} identity for rollback: {new} -> {old}')
    for folder, old, new in reversed(state['branches']):
        if 'branch:' + folder not in attempted or 'back-branch:' + folder in done:
            continue
        try:
            cur_branch = git(state, folder, 'branch', '--show-current')
        except (OSError, subprocess.CalledProcessError) as exc:
            errors.append(f'Cannot inspect lead branch for rollback ({folder}): {exc}')
            continue
        if cur_branch not in (old, new):
            errors.append(f'Unexpected lead branch for rollback ({folder}): {cur_branch}')
    if {'files', 'install', 'access'} & attempted:
        try:
            units = rollback_units(state) if 'install' in attempted else ()
            return_plan(state, attempted, (str(UNITS / u) for u in units))
        except (OSError, ValueError) as exc:
            errors.append(str(exc))
    if not automatic and 'reversing' not in state and state.get('last') == ['forward', 'done'] and not any(s == 'back' or s.startswith('back-') for s in (*done, *state.get('attempted', ()))) and (b_errs := browser_rest(state, new_layout=True, check_marker=False)):
        errors.append('Browser check refused (--back): ' + '; '.join(b_errs) + '. Nothing was changed; leave the browser off; bring back the Chromium version that fits, or have the lead move the .partial aside; then repeat the same --back command.')
    require(not errors, 'Rollback preflight refused (nothing changed); repair this, then repeat --back:\n'
            + '\n'.join(dict.fromkeys(errors)))


def unit_active(unit, timeout=15):
    out = run('systemctl', 'show', '-p', 'ActiveState', '--value', unit, read=True, timeout=min(15, timeout))
    return out.strip() if isinstance(out, str) else ''

def stop_hermes_install_units():
    deadline, pending = time.monotonic() + HERMES_STOP_WAIT, []
    def budget():
        left = deadline - time.monotonic()
        require(left > 0, 'Hermes installer unit did not stop: ' + ', '.join(pending) +
                (f'; stop it with `sudo systemctl stop {pending[0]}` and retry --back.' if pending else ' (inventory)'))
        return min(10, left)
    def busy():
        return sorted(u for u in active_units(budget()) if HERMES_INSTALL_UNIT.fullmatch(u))
    pending = busy()
    if pending:
        run('systemctl', 'stop', '--no-block', *pending, check=False, timeout=budget())
        while pending := busy():
            time.sleep(min(0.5, budget()))

def back(state, *, automatic=False):
    attempted = set(state.get('reversing', state.get('attempted', ())))
    boot_changed = bool(state.get('boot')) and boot_id() != state['boot']
    back_preflight(state, attempted, automatic=automatic)
    if 'reversing' not in state:
        state['reversing'] = list(state.get('attempted', ()))
        save(state, 'back', 'pending')
    aside = state.setdefault('aside', [])
    need_restore = needs_restore(state, attempted)
    if 'install' in attempted or any(s.startswith('move:') for s in attempted):
        orca_st = unit_active('orca-serve.service')
        if orca_st == 'failed':
            run('systemctl', 'reset-failed', 'orca-serve.service')
            orca_st = unit_active('orca-serve.service')
            if orca_st == 'inactive':
                print('Cleared failed state of orca-serve.service.', file=sys.stderr, flush=True)
        require(orca_st in ('', 'inactive'), f'Orca state: {orca_st}. Run sudo systemctl stop orca-serve.service '
                'under the approved shutdown procedure, then repeat the same --back command.')
    if state.get('restored'):
        return finish_back(state, attempted, boot_changed)
    installed_units = []
    if 'install' in attempted:
        installed_units = sorted(u for u in rollback_units(state) if exists(UNITS / u))
        om_slice = ['om.slice'] if str(run('systemctl', 'show', '-p', 'LoadState', '--value', 'om.slice', read=True) or '').strip() == 'loaded' else []
        if (installed_units or om_slice) and 'back-stop' not in state['done']:
            run('systemctl', 'daemon-reload')
        disable_units = [u for u in installed_units if not u.endswith('.slice')] + list(state.get('keep_enabled', ()))
        once(state, 'back-disable', lambda: control('disable', disable_units))
        if 'back-stop' in state['done']:
            start_guard(state, 'services')
            stop_hermes_install_units()
            check_admission_handlers(undo=True, state=state)
        once(state, 'back-stop', lambda: stop_units(state, sorted(set(installed_units + om_slice)), True))
        service_barrier(True)
    elif need_restore or 'creators-off' in attempted or any(s.startswith(('move:', 'user:', 'group:', 'agents')) for s in attempted):
        start_guard(state, 'services')
        check_admission_handlers(undo=True, old=True, state=state)
        service_barrier(False)
    if 'enable' in attempted or 'mount' in attempted:
        mounts = [u for _, u in state['units'] if u.endswith('.mount')]
        present = [u for u in mounts if exists(UNITS / u)]
        if 'enable' in attempted:
            once(state, 'back-mount-disable', lambda: control('disable', present))
        if 'mount' in attempted:
            path = state['download_mount'][1]
            checked_dir(Path(path).parent, state)
            if os.path.ismount(path) and 'back-mount' in state['done']:
                state['done'].remove('back-mount')
            once(state, 'back-mount', lambda: control('stop', mounts if os.path.ismount(path) else present))
            require(not os.path.ismount(path), 'New Downloads mount is still busy.')
            return_entry(Path(path) / 'entry', state)

    watched, displaced, targets = return_plan(state, attempted, (str(UNITS / u) for u in installed_units))
    check_writers(watched)
    if 'cleanup_ids' not in state:
        ledger = {}
        if DATA in watched and om_kit._owned(DATA / 'install-files.json', False):
            with contextlib.suppress(OSError, ValueError, store.StoreError):
                ledger = store.read_json(DATA / 'install-files.json', strict=True)
        for path in targets:
            _, raw = om_manage.read_regular_stable(path, require_single_link=True)
            digest = hashlib.sha256(raw).hexdigest()
            if not isinstance(ledger, dict) or ledger.get(str(path)) != digest:
                keep_copy(BASE / ('return-copy-' + digest), raw, f'{path} saved at')
        state['cleanup_ids'] = {str(p): [i.st_ino, i.st_ctime_ns, p.parent.stat().st_ino] for p, (i, _) in targets.items()}
        save(state, 'back-targets', 'done')
    if need_restore or any(s.startswith('move:') for s in attempted):
        once(state, 'back-records', lambda: state.update(back_records=records(
            state['home'], DATA.with_name('ce-dev'), state['moves'], boot_changed)))
    if 'install' in attempted:
        once(state, 'back-creators-off', lambda: retire_creators(state, undo=True))
    reverse_edits(state)
    if 'policy' in state:
        once(state, 'back-policy', lambda: policy_directory(state, undo=True))
    for path, prefix in displaced.items():
        if exists(path):
            if prefix.startswith('.os-return-'):
                checked_dir(path)
            move_aside(path, prefix + str(time.time_ns()), aside, state=state)
    for path, (info, root) in targets.items():
        if root and exists(path):
            mutate(path, info, root=root, state=state)
    for folder, old, new in reversed(state['branches']):
        if 'branch:' + folder in attempted:
            once(state, 'back-branch:' + folder, lambda: branch(state, folder, new, old))
    if 'phone-store' in attempted and len(state.get('phone_store', ())) == 5:
        store_old, om_store, saved_store, dev, ino = state['phone_store']
        once(state, 'back-phone-store', lambda: rename(Path(saved_store), Path(om_store), dev, ino,
                                                       aside=aside, state=state, final_parent=str(Path(store_old).parent),
                                                       boot_changed=boot_changed))
    for a, b, *ident in reversed(state['moves']):
        if 'move:' + a in attempted and not (boot_changed and _is_run_path(a)):
            once(state, 'back-move:' + a, lambda a=a, b=b, ident=ident: rename(
                Path(b), Path(a), *ident, aside=aside, state=state, boot_changed=boot_changed))
    for kind, old, new, number in reversed(state['accounts']):
        if kind + ':' + old in attempted:
            once(state, 'back-' + kind + ':' + old, lambda: account_move(kind, new, old, number))
    if 'browser-folders' in attempted:
        once(state, 'back-browser-folders', lambda: browser_folders(state, undo=True))
    if need_restore:
        once(state, 'back-restore', lambda: restore(state))
        if 'install' in attempted and exists(Path('/var/lib/ce-dev/rollback')):
            print('Note: new entries added under /var/lib/ce-dev/rollback during the move were kept; the next ordinary release prunes them.', file=sys.stderr, flush=True)
    if 'access' in attempted:
        loaded = read_sshd_backup(state)
        if loaded is not None and state['access']:
            for path, info, raw, data, mode in login_repairs(state):
                if info:
                    keep_copy(BASE / ('return-copy-' + hashlib.sha256(raw).hexdigest()), raw,
                              f'{path} ({stat.S_IMODE(info.st_mode):04o}) saved at')
                def unchanged():
                    current, latest = om_manage.read_regular_stable(path, require_single_link=True)
                    require(latest == raw and (info is None or move_agents.stat_key(current) == move_agents.stat_key(info)),
                            f'Changing login file: {path}')
                checked_dir(path.parent)
                store.write_atomic(path, data, mode, before_replace=unchanged)
            # While old and new drops coexist, switch to old explicit paths before removing the new ones.
            _, pairs, drops = check_proof(state, undo=True, publish=True)
            lines = '\n'.join('Include ' + str(p) for p in drops if p not in pairs.values())
            text = loaded[0].decode().replace('Include /etc/ssh/sshd_config.d/*.conf', lines)
            state['ssh_return'] = hashlib.sha256(text.encode()).hexdigest()
            save(state, 'back-ssh', 'pending')
            publish_ssh(text, loaded[1], state)
        if loaded is None:
            ssh_mutated = exists(SSH) and 'Include /etc/ssh/sshd_config.d/*.conf' not in SSH.read_text().splitlines()
            require(not ssh_mutated,
                    'Cannot restore mutated /etc/ssh/sshd_config: saved SSH backup missing or digest mismatch; '
                    'leaving /etc/ssh/sshd_config and /etc/ssh/sshd_config.d/00-om.conf untouched.')
            print('Leaving /etc/ssh/sshd_config unchanged: saved SSH backup missing or digest mismatch.',
                  file=sys.stderr, flush=True)
        for path, (info, root) in targets.items():
            if not root and exists(path):
                mutate(path, info)
                if path.parent.parent == UNITS and path.parent.name.endswith('.d'):
                    with contextlib.suppress(OSError):
                        mutate(path.parent, path.parent.lstat())
        if loaded is not None:
            if state['access']:
                check_proof(state, undo=True, publish=True)
            publish_ssh(loaded[0].decode(), loaded[1], state)
        else:
            check_access()
            run('systemctl', 'reload', 'sshd')
        run('systemctl', 'daemon-reload')
        if 'install' in attempted or 'files' in attempted:
            reset_units = sorted({new for _, new in (*state['units'], *unit_pairs(state['home'])) if '@.' not in new})
            if reset_units:
                run('systemctl', 'reset-failed', *reset_units, check=False)
        run(BIN, 'host', 'update', 'integrity')
    state['restored'] = True
    save(state, 'back-restored', 'done')
    finish_back(state, attempted, boot_changed)

def finish_back(state, attempted, boot_changed):
    agent_issues = []
    if 'agents' in attempted or ('install' in attempted and state.get('agent_fields')):
        def keep_agent(src, dst):
            info = src.lstat()
            home = Path(state['home'])
            temp = state.get('agent_temp', [None])[0] == str(src)
            require(src.is_relative_to(home) and src.parent.lstat().st_uid == state['uid']
                    and (info.st_uid == state['uid'] or temp and info.st_uid == 0)
                    and not stat.S_ISLNK(info.st_mode), f'Unexpected agent file: {src}')
            check_writers([src])
            launcher = str(src.relative_to(home)) in move_agents.NEON_WRAPPERS
            outside = temp or launcher and SETTINGS_OLD_RE.search(src.read_text(errors='ignore'))
            move_aside(src, dst.name, state['aside'], state=state, info=info, folder=home if outside else None)
        agent_issues = once(state, 'back-agents', lambda: move_agents.main(
            state, 'back', on_aside=keep_agent, checkpoint=save, check=lambda folder, info: check_folder(folder, info, state)),
                            retry_on_issues=True)
    browser_warn = None
    if 'stop' in attempted and state.get('started_boot') != boot_id():
        if boot_changed and 'install' in attempted and state.get('om_tmpfiles_dirs'):
            _rmdir_tmpfiles(state['om_tmpfiles_dirs'], om_sockets=True, state=state)
        if boot_changed:
            tmpfiles = [p for p in state.get('originals', ())
                        if Path(p).parent == TMPFILES and p.endswith('.conf') and exists(Path(p))]
            if tmpfiles:
                checked_dir(TMPFILES)
                run('systemd-tmpfiles', '--create', *tmpfiles)
        browser_warn = browser_hold(state)
        _enable_with_kept([u for u in state['enabled'] if not (browser_warn and u == 'ce-browser.service')], state.get('keep_enabled', ()))
        if 'download_mount' in state and not os.path.ismount(state['download_mount'][0]):
            checked_dir(Path(state['download_mount'][0]), state)
        lift_and_start(state, [u for u in state['active'] if not (browser_warn and u == 'ce-browser.service')])
        if 'download_mount' in state:
            require(os.path.ismount(state['download_mount'][0]), 'Original Downloads mount missing.')
        state['started_boot'] = boot_id()
    if browser_warn: print('Summary: ' + browser_warn, flush=True)
    if agent_issues:
        state['unrestored_agents'] = agent_issues
        save(state, 'back', 'incomplete')
        raise ValueError('Rollback restored the layout, but left agent files unrestored: ' + ', '.join(agent_issues))
    state.pop('unrestored_agents', None)
    save(state, 'back', 'done')
    # Keep a distinct record and backup for each attempt, including a second forward run.
    number = state.get('backup_number')
    suffix = number or str(time.time_ns())
    archive = BASE / 'before.tar'
    info = archive.lstat() if number and exists(archive) else None
    if info and stat.S_ISREG(info.st_mode):
        with archive.open('rb') as stream:
            if hashlib.file_digest(stream, 'sha256').hexdigest() != state.get('backup'):
                info = None
    mutate(JOURNAL, JOURNAL.lstat(), BASE / ('returned-' + suffix + '.json'))
    if info and stat.S_ISREG(info.st_mode):
        mutate(archive, info, BASE / ('before-' + suffix + '.tar'))


def today():
    return datetime.datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()

def _check_back_idle():
    busy = ('active', 'activating', 'deactivating')
    require(unit_active('os-layout-back.service') not in busy,
            'Undo of the rename is already running; follow with: journalctl -u os-layout-back -f')
    require(unit_active('os-layout-move.service') not in busy,
            'Rename is still running; nothing changed. Stop it with `sudo systemctl stop os-layout-move.service`, then run --back.')

def _acquire_lock(fd, wait=False):
    deadline = time.monotonic() + (LOCK_WAIT if wait else 0.0)
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if not wait or time.monotonic() >= deadline:
                raise ValueError('Another rename or undo operation is already running; nothing was changed.') from None
            time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    option = parser.add_mutually_exclusive_group()
    option.add_argument('--back', action='store_true')
    option.add_argument('--back-run', action='store_true', help=argparse.SUPPRESS)
    option.add_argument('--prove-access', action='store_true')
    option.add_argument('--continue', dest='resume', action='store_true')
    args = parser.parse_args()
    os.umask(0o077)
    os.chdir('/')
    proof = identity()
    if args.back:
        _check_back_idle()
    with contextlib.ExitStack() as stack:
        lock = os.open(BASE, os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, lock)
        _acquire_lock(lock, wait=(args.resume or args.back_run))
        hold()
        if exists(JOURNAL):
            state = json.loads(JOURNAL.read_bytes())
            require(state['commit'] == proof['commit'], 'Finish the original move with its original checked copy.')
        else:
            require(not (args.back or args.back_run or args.prove_access or args.resume), 'No move in progress.')
            state = preflight(proof)
        if args.back:
            _check_back_idle()
            back_preflight(state, set(state.get('reversing', state.get('attempted', ()))))
            if 'reversing' not in state:
                state['reversing'] = list(state.get('attempted', ()))
                save(state, 'back', 'reserved')
            fcntl.flock(lock, fcntl.LOCK_UN)
            try:
                run('systemd-run', '--collect', '--unit=os-layout-back', '--property=Type=exec',
                    '/usr/bin/python3', '-IB', TREE / 'tools/move-layout.py', '--back-run')
            except Exception as exc:
                raise ValueError(f'Undo is reserved in move.json, but os-layout-back.service failed to start ({exc}); repeat --back.') from None
            print('Undo of the rename started in os-layout-back.service; follow with: journalctl -u os-layout-back -f')
            return
        if args.back_run:
            back(state)
            return
        require('reversing' not in state, 'Finish --back first.')
        require('stop' not in state.get('attempted', ()),
                'Move already stopped services; run --back first, then start fresh.')
        if args.resume:
            require(state.get('approved') == today(), 'Owner approval must be renewed today.')
            forward(state, proof)
            return
        require(os.environ.get('SUDO_USER') == state['owner'], 'Use the owner login.')
        check_serve()
        if exists(JOURNAL):
            browser_folders(state, inspect_only=True)
        if args.prove_access:
            require('access' in state['done'] and 'login' not in state['done'], 'No pending access proof.')
            require(fresh_login(state) != state['original_login'], 'Keep the original connection open.')
            once(state, 'login', lambda: None)
        elif 'access' in state['done'] and 'login' not in state['done']:
            print('Open a new owner SSH login and repeat with --prove-access.')
            return
        if state.get('approved') != today():
            day = today()
            require(sys.stdin.isatty() and input('After owner approval today, enter the reviewed commit: ') ==
                    proof['commit'] and today() == day, 'No approval for this release today.')
            state['approved'] = day
        save(state, 'launch', 'done')
        fcntl.flock(lock, fcntl.LOCK_UN)
        run('systemd-run', '--collect', '--unit=os-layout-move', '--property=Type=exec',
            '/usr/bin/python3', '-IB', TREE / 'tools/move-layout.py', '--continue')
        if args.prove_access or 'login' in state['done']:
            print('Rename started in os-layout-move.service; follow with: journalctl -u os-layout-move -f')
        else:
            print('Access check started in os-layout-move.service; follow with: journalctl -u os-layout-move -f '
                  '(then open a second SSH window and repeat with --prove-access).')


if __name__ == '__main__':
    main()
