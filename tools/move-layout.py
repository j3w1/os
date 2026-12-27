#!/usr/bin/env python3
"""One manual layout transition, launched with python3 -IB from a verified Cut tree."""
import argparse
import contextlib
import datetime
import fcntl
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
import time
from zoneinfo import ZoneInfo

TREE = Path(__file__).resolve().parents[1]
BASE = TREE.parent
sys.path.insert(0, str(TREE / 'kit/lib'))
sys.path.insert(1, str(TREE / 'tools'))
import move_agents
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
    '~/.local/state': 'dev browser', '~/Downloads': 'browser',
}
USERS = ('hermes', 'telegram')
GROUPS = (*USERS, 'admin', 'browser', 'browser-auth', 'dev-phone-client')
ACCESS = ('/etc/sudoers.d/10-ce-editor', '/etc/sudoers.d/20-ce-owner',
          '/etc/ssh/sshd_config.d/00-ce-dev.conf', '/etc/ssh/sshd_config.d/00-ce-devbox.conf')
UNITS = Path('/etc/systemd/system')
OLD = Path('/etc/ce-dev')
NEW = Path('/etc/om')
SSH = Path('/etc/ssh/sshd_config')
DATA = Path('/var/lib/om')
BIN = Path('/usr/local/bin/omctl')
LINK = BIN.with_name('ce-dev')
JOURNAL = BASE / 'move.json'
ROLES = Path('/var/lib/ce-dev/admin/roles')
SWEEPS = ('ce-monitor.service', 'ce-om-projection.service', 'ce-om-projection-inputs.service')
ENV = {'PATH': '/usr/bin:/usr/sbin', 'LANG': 'C.UTF-8', 'HOME': '/root'}


def run(*args, read=False):
    return subprocess.run(args, env=ENV, check=True, text=True, stdout=subprocess.PIPE if read else None).stdout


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


def checked_dir(path):
    for folder in (path, *path.parents):
        info = folder.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022,
                f'Unprotected release directory: {folder}')


def identity():
    require(os.geteuid() == 0 and sys.flags.isolated and sys.dont_write_bytecode,
            'Use sudo python3 -IB from the checked release.')
    require(BASE == Path('/var/lib/os-move') and TREE.name == 'tree', 'Use the independent protected release folder.')
    checked_dir(TREE)
    require(not BASE.stat().st_mode & 0o077, 'The move directory must be private to root.')
    source = BASE / 'source.json'
    require(om_kit._owned(source, False), 'Unprotected release record.')
    proof = json.loads(source.read_bytes())
    om_kit._require_protected_cut(TREE, proof)
    _, digest = protected.verify_manifest_tree(TREE)
    require(proof.get('manifest_digest') == digest and proof.get('state') == 'verified',
            'Verify the Cut manifest and release identity first.')
    return proof


def save(state, step, outcome):
    state['last'] = [step, outcome]
    om_manage.atomic(JOURNAL, json.dumps(state, sort_keys=True) + '\n', 0o600)
    with (BASE / 'steps.log').open('a') as log:
        print(time.time_ns(), state['commit'], step, outcome, file=log, flush=True)
        os.fsync(log.fileno())
    om_manage._sync_parent(JOURNAL)


def once(state, step, action):
    if step in state['done']:
        return
    state.setdefault('attempted', []).append(step)
    save(state, step, 'pending')
    action()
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


def records(home, var):
    root = var / 'admin'
    result = {}
    for path in (root / 'watch.json', root / 'owner-requests', Path(home) / '.local/state/pod'):
        if exists(path):
            require(not path.is_symlink(), 'Saved record root must be real.')
            result[path.name] = (fingerprint(path) if path.is_dir() else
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
    if kind == 'group':
        run('groupmod', '-n', new, old)
    else:
        args = ['-d', '/home/' + new] if pwd.getpwnam(old).pw_dir == '/home/' + old else []
        run('usermod', '-l', new, *args, old)
    require(account(kind, new) == number and account(kind, old) is None, 'Numeric identity changed.')


def rename(old, new, dev, ino):
    """An interrupted rename is complete only if the original inode reached the target."""
    require(old.parent == new.parent, 'Move must stay in the same directory.')
    fd = om_manage._open_parent_nofollow(old)
    try:
        def entry(name):
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                return None
            return info.st_dev, info.st_ino
        a, b = entry(old.name), entry(new.name)
        if a is None and b == (dev, ino):
            return
        require(a == (dev, ino) and b is None, f'Unexpected source or occupied target: {old} -> {new}')
        om_manage._renameat2(fd, old.name, new.name, om_manage._RENAME_NOREPLACE)
        os.fsync(fd)
    finally:
        os.close(fd)


def hold():
    import om_hold
    om_hold.assert_no_hold('layout move')
    old = Path('/var/lib/ce-dev-stage-d')
    if exists(old):
        checked_dir(old)
        require(not exists(old / 'hold'), 'Release blocked by the existing maintenance hold.')


def unit_pairs(home):
    # Derive names from the shipped unit inventory, never a wildcard over installed units.
    templates = TREE / 'kit/templates'
    names = {p.name for p in templates.glob('om-*') if p.suffix in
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
    path = Path(home) / 'Downloads/ce-browser'
    if exists(path):
        yield tuple(run('systemd-escape', '--path', '--suffix=mount', str(p), read=True).strip()
                    for p in (path, path.with_name('om-browser')))


def preflight(proof):
    hold()
    checked_dir(OLD)
    settings = om_settings.load(OLD / 'settings.toml', check_machine=True)
    om_settings.check_not_invented(settings)
    home = settings['home']
    state = dict(commit=proof['commit'], home=home, owner=settings['linux_user'], done=[],
                 moves=[], accounts=[], access=[], units=[], active=[], enabled=[], edits=[])
    state['boot'] = Path('/proc/sys/kernel/random/boot_id').read_text()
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
    state['original_login'] = inspect(lambda: fresh_login(state))
    inspect(lambda: run(BIN, 'host', 'update', 'integrity'))
    check(run('systemctl', 'show', '-p', 'ActiveState', '--value', 'orca-serve.service',
                read=True).strip() == 'inactive', 'Finish the approved Orca shutdown first.')
    for old, new in paths(home):
        check(not exists(new), f'Target exists: {new}')
        if exists(old):
            check(stat.S_ISDIR(old.lstat().st_mode), f'Expected a real directory: {old}')
            check(old.resolve() == old, f'Unsafe directory: {old}')
            if os.path.ismount(old):
                check(old == Path(home) / 'Downloads/ce-browser', f'Unexpected mount: {old}')
                state['download_mount'] = [str(old), str(new)]
            state['moves'].append([str(old), str(new)])
    for name in ('/var/lib/ce-dev', '/usr/local/lib/ce-dev'):
        check([name, str(Path(name).with_name('om'))] in state['moves'], f'Missing installation: {name}')
    previous = om_kit.installed_release(Path('/usr/local/lib/ce-dev'))
    check(previous['state'] == 'ok' and re.fullmatch(r'0\.6\.\d+', previous['version']) and
            int(previous['version'].split('.')[-1]) >= 632, 'Unrecognized starting release.')
    state['previous'] = previous['source_commit']
    check(not exists(Path('/var/lib/ce-dev/access-transaction/lock')) or
            json.loads(Path('/var/lib/ce-dev/access-transaction/transaction.json').read_bytes())['state'] != 'ARMED',
            'Complete the pending SSH transaction first.')
    # Source promotion replaces the destination directory. Keep the entire previous
    # installed release on the original disk for reversal, outside the new tree.
    saved = '/usr/local/lib/.os-before-move'
    check(not exists(Path(saved)), 'Previous installed copy already exists.')
    for pair in state['moves']:
        if pair[0] == '/usr/local/lib/ce-dev':
            pair[1] = saved
    check(not exists(Path('/etc/tmpfiles.d/om-neighbour.conf')), 'Neighbour configuration already exists.')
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
    taken = set(run('systemctl', 'list-unit-files', '--no-legend', '--no-pager', read=True).split())
    taken.update(run('systemctl', 'list-units', '--all', '--no-legend', '--no-pager', read=True).split())
    for old, new in unit_pairs(home):
        check(not exists(UNITS / new), f'Target unit exists: {new}')
        check(new not in taken, f'Target unit is already loaded: {new}')
        if exists(UNITS / old):
            check(om_kit._owned(UNITS / old, False), 'Unexpected unit type: ' + old)
            state['units'].append([old, new])
    for file in UNITS.glob('ce-*'):
        check(file.name.removesuffix('.d') in dict(state['units']), f'Unrecognized old unit: {file.name}')
    check(BIN.is_symlink() and BIN.resolve() == Path('/usr/local/lib/ce-dev/bin/omctl'),
            'Unrecognized installed command.')
    if BIN.is_symlink():
        state['entry'] = os.readlink(BIN)
    if LINK.is_symlink() and LINK.resolve().is_relative_to('/usr/local/lib/ce-dev'):
        state['alias'] = os.readlink(LINK)
    inspect(lambda: plan_files(state, check))
    inspect(lambda: role_plan(state))
    state['uid'] = inspect(lambda: pwd.getpwnam(state['owner']).pw_uid)
    inspect(lambda: move_agents.main(state, 'plan'))
    if 'download_mount' in state:
        check(any(u.endswith('.mount') for u in state['active']), 'Downloads mount has no active managed unit.')
    require(not errors, 'Preflight refused:\n' + '\n'.join(dict.fromkeys(errors)))
    return state


OWN_MANAGED = (
    'access', 'admin', 'agent', 'browser', 'disk', 'download', 'editor', 'gov', 'govf', 'govr', 'govx',
    'hermes', 'home', 'mariadb', 'monitor', 'operator', 'orca', 'owner', 'pm', 'postgresql',
    'preview', 'project', 'root', 'secrets', 'telegram', 'theme', 'workloads', 'workspace',
)


def managed_name(text):
    # Apply only to known OS paths, never to unrelated foreign paths or record format names.
    if 'ce-dev-analysts' in text:
        return text
    text = text.replace('/ce-dev-stage-d', '/om-hold').replace('/_ce-dev', '/_omctl')
    text = text.replace('.ce_browser.json', '.om_browser.json')
    text = text.replace('/bash_completion.d/ce-dev', '/bash_completion.d/omctl')
    text = re.sub(r'(?<=[/.-])ce-(?:dev-|om-)', 'om-', text)
    text = re.sub(r'(?<=[/.-])ce-dev(?=[/.]|$)', 'om', text)
    return re.sub(r'(?<=[/.-])ce-(?=(?:' + '|'.join(OWN_MANAGED) + r')(?:[/.@_-]|$))', 'om-', text)


def plan_files(state, check):
    home = Path(state['home'])
    ledger = Path('/var/lib/ce-dev/install-files.json')
    require(om_kit._owned(ledger, False), 'Missing managed-file inventory.')
    files = json.loads(ledger.read_bytes())
    require(isinstance(files, dict), 'Invalid managed-file inventory.')
    paths = set()
    targets = set()
    for key, digest in files.items():
        path = Path(key)
        require(all(path != home / rel for rel in move_agents.FILES), 'Agent settings in managed inventory.')
        require(path.is_absolute() and '..' not in path.parts and
                any(path.is_relative_to(p) for p in (Path('/etc'), Path('/usr/local'), home, Path('/home/ce-hermes'))),
                'Unexpected managed path. Review the inventory before moving.')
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
    if exists(OLD / 'browser-download-cap.json'):
        import om_browser_download_cap as cap
        for dest in [cap.UDEV_RULE_PATH, *cap.DROPIN_PATHS]:
            original = Path(str(dest).replace('om-', 'ce-'))
            check(om_kit._owned(original, False) and not exists(dest), 'Unexpected download mount policy.')
            paths.add(original)
            targets.add(dest)
    state['originals'] = sorted(map(str, paths))
    state['targets'] = sorted(map(str, targets))
    state['ledger'] = {managed_name(k): v for k, v in files.items()}
    check(len(files) == len(state['ledger']), 'Two managed paths would merge.')
    for old, new in state['units']:
        if '@.' in old:
            continue
        active = run('systemctl', 'show', '-p', 'ActiveState', '--value', old, read=True).strip()
        if old in SWEEPS:
            check(active in ('active', 'activating', 'deactivating', 'inactive'), f'Failed scheduled unit: {old}')
            continue
        check(active in ('active', 'inactive'), f'Unit is not settled: {old}')
        if active == 'active':
            state['active'].append(old)
        if run('systemctl', 'show', '-p', 'UnitFileState', '--value', old, read=True).strip() == 'enabled':
            state['enabled'].append(old)


def backup(state):
    shutil.copy2(SSH, BASE / 'original-sshd')
    names = {'/etc/passwd', '/etc/shadow', '/etc/group', '/etc/gshadow', *state['originals']}
    names.update(old for old, new in state['moves'] if not old.startswith('/run/'))
    names.update(state['edits'])
    # Do not descend through unrelated mounts or copy transient sockets.
    roots = [key.lstrip('/') for key in sorted(names) if not any(str(p) in names for p in Path(key).parents)]
    archive = BASE / 'before.tar'
    run('tar', '--acls', '--xattrs', '--one-file-system', '--sparse', '-cpf', archive, '-C', '/', '--', *roots)
    run('tar', '--acls', '--xattrs', '--compare', '-f', archive, '-C', '/')
    with archive.open('rb') as stream:
        os.fsync(stream.fileno())
        state['backup'] = hashlib.file_digest(stream, 'sha256').hexdigest()


def check_access():
    run('visudo', '-c')
    run('sshd', '-t')
    from om_policy import sshd_violations
    require(not sshd_violations(run('sshd', '-T', read=True)), 'Unexpected effective SSH policy.')
    run('systemctl', 'reload', 'sshd')


def access(state):
    for a, b in state['access']:
        old, new = Path(a), Path(b)
        if not exists(new):
            with new.open('xb') as target:
                target.write(old.read_bytes())
                os.fchmod(target.fileno(), stat.S_IMODE(old.stat().st_mode))
                target.flush()
                os.fsync(target)
        require(om_kit._owned(new, False) and new.read_bytes() == old.read_bytes(), 'Login policy changed.')
    # AllowUsers is additive. Keep the old file intact but load only the new copy.
    drops = sorted(SSH.with_name('sshd_config.d').glob('*.conf'))
    lines = []
    for drop in drops:
        require(re.fullmatch(r'[A-Za-z0-9_.-]+', drop.name), 'Unsafe SSH include name.')
        if str(drop) not in ACCESS:
            lines.append('Include ' + str(drop))
    original = BASE / 'original-sshd'
    om_manage.atomic(SSH, original.read_text().replace('Include /etc/ssh/sshd_config.d/*.conf', '\n'.join(lines)),
                     stat.S_IMODE(original.stat().st_mode))
    check_access()
    state['login_after'] = time.clock_gettime(time.CLOCK_BOOTTIME)
    state['boot'] = Path('/proc/sys/kernel/random/boot_id').read_text()


def fresh_login(state):
    require(os.environ.get('SUDO_USER') == state['owner'] and
            Path('/proc/sys/kernel/random/boot_id').read_text() == state['boot'],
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
        run('systemctl', action, *units)


def quiesce(state):
    triggers = [u for u in state['active'] if u.endswith(('.timer', '.path'))]
    if triggers:
        control('stop', triggers)
    sweeps = [u for u in SWEEPS if u in dict(state.get('units', ()))]
    if sweeps:
        # Order a single bounded barrier after the oneshots. Never start or interrupt them.
        try:
            subprocess.run(['systemd-run', '--wait', '--collect', '-p', 'After=' + ' '.join(sweeps),
                            '/usr/bin/true'], env=ENV, timeout=60, check=True)
        except subprocess.TimeoutExpired:
            pass
        for unit in sweeps:
            require(run('systemctl', 'show', '-p', 'ActiveState', '--value', unit, read=True).strip() == 'inactive',
                    'Scheduled job did not finish: ' + unit)
    control('stop', [u for u in state['active'] if u not in triggers])
    if 'download_mount' in state:
        require(not os.path.ismount(state['download_mount'][0]), 'Downloads did not unmount.')
    control('disable', state['enabled'])
    state['records'] = records(state['home'], Path('/var/lib/ce-dev'))
    for pair in state['moves']:
        path = Path(pair[0])
        if not exists(path) and str(path).startswith('/run/'):
            continue  # systemd has removed its RuntimeDirectory
        info = path.lstat()
        require(stat.S_ISDIR(info.st_mode) and not os.path.ismount(path), f'Busy or unsafe directory: {path}')
        pair.extend([info.st_dev, info.st_ino])


def install(proof):
    """Hand the verified bytes to the existing protected manual installer."""
    parent = DATA / 'release-src' / (proof['commit'][:12] + '-' + str(time.time_ns()))
    source = parent / 'tree'
    parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    checked_dir(parent)
    if not exists(source):
        stage = parent / ('stage-' + str(time.time_ns()))
        shutil.copytree(TREE, stage, symlinks=True)
        stage.rename(source)
    checked_dir(source)
    require(protected.verify_manifest_tree(source)[1] == proof['manifest_digest'], 'Staged copy changed.')
    om_kit._save(parent, dict(proof, path=str(source), origin='manual'))
    run('/usr/bin/python3', '-IB', source / 'kit/bin/omctl', 'host', 'update', 'apply', '--no-pull', '--yes')
    run(BIN, 'host', 'update', 'integrity')
    require(om_kit.installed_release().get('source_commit') == proof['commit'], 'Wrong installed release.')


def prepare_files(state):
    ledger = DATA / 'install-files.json'
    om_manage.atomic(ledger, json.dumps(state['ledger'], indent=2) + '\n', 0o600)
    for pair in state['access']:
        old, new = map(Path, pair)
        require(om_kit._owned(new, False), 'New login policy disappeared.')
        if exists(old):
            require(old.read_bytes() == new.read_bytes(), 'Login policy changed after verification.')
            old.unlink()
    original = BASE / 'original-sshd'
    om_manage.atomic(SSH, original.read_text(), stat.S_IMODE(original.stat().st_mode))
    check_access()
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
        if (path.parent in (UNITS, Path('/etc/sysusers.d'), Path('/etc/tmpfiles.d'),
                            Path('/etc/profile.d'), Path('/etc/udev/rules.d'), Path('/etc/sysctl.d'),
                            Path('/etc/systemd/journald.conf.d'), Path('/etc/php/conf.d')) or
                path.parent.parent == UNITS and path.parent.name.endswith('.d')) and (
                managed_name(filename) != filename or path.name in dict(state['units'])):
            path.unlink(missing_ok=True)
    if 'alias' in state and LINK.is_symlink() and os.readlink(LINK) == state['alias']:
        LINK.unlink()
    run('systemctl', 'daemon-reload')


def compatibility():
    # The neighbour still consumes these paths after a reboot.
    if (NEW / 'neighbour.json').exists():
        OLD.mkdir(mode=0o755, exist_ok=True)
        checked_dir(OLD)
        name = OLD / 'neighbour.json'
        if not exists(name):
            name.symlink_to(NEW / name.name)
        require(name.is_symlink() and name.resolve() == NEW / name.name, 'Unexpected neighbour path.')
    config = Path('/etc/tmpfiles.d/om-neighbour.conf')
    om_manage.atomic(config, 'L /run/ce-secrets - - - - /run/om-secrets\n', 0o644)
    run('systemd-tmpfiles', '--create', config)


def forward(state, proof):
    once(state, 'backup', lambda: backup(state))
    once(state, 'access', lambda: access(state))
    if 'login' not in state['done']:
        print('Use a new SSH connection and run the same command with --prove-access.')
        return
    if 'files' not in state['done']:
        pid, start = state['original_login']
        require((Path('/proc') / str(pid) / 'stat').read_text().rsplit(')', 1)[1].split()[19] == start,
                'Original SSH connection lost. Return with --back.')
    once(state, 'stop', lambda: quiesce(state))
    if state.get('agent_fields'):
        once(state, 'agents', lambda: move_agents.main(state, 'forward'))
    for kind, old, new, number in state['accounts']:
        once(state, kind + ':' + old, lambda: account_move(kind, old, new, number))
    for a, b, *identity in state['moves']:
        if identity:
            once(state, 'move:' + a, lambda: rename(Path(a), Path(b), *identity))
    om_settings.load(NEW / 'settings.toml', check_machine=True)
    for folder, old, new in state['branches']:
        once(state, 'branch:' + folder, lambda: branch(state, folder, old, new))
    for source in state['edits']:
        once(state, 'edit:' + source, lambda: edit(state, source))
    once(state, 'files', lambda: prepare_files(state))
    require(state['approved'] == today(), 'Renew owner approval before installing.')
    if 'download_mount' in state:
        once(state, 'mount', lambda: control('start', [u for u in dict(state['units']).values() if u.endswith('.mount')]))
        require(os.path.ismount(state['download_mount'][1]), 'New Downloads mount missing.')
    once(state, 'install', lambda: install(proof))
    if state.get('agent_fields'):
        once(state, 'agent-readback', lambda: move_agents.main(state, 'installed'))
    once(state, 'compatibility', compatibility)
    require(records(state['home'], DATA) == state['records'], 'Saved record count or content changed.')
    units = dict(state['units'])
    once(state, 'enable', lambda: control('enable', [units[u] for u in state['enabled']]))
    once(state, 'start', lambda: control('start', [units[u] for u in state['active']]))
    save(state, 'forward', 'done')


def git(state, folder, *args):
    return run('runuser', '-u', state['owner'], '--', 'git', '-C', folder, *args, read=True).strip()


def role_plan(state):
    state['branches'] = []
    state['records_without_folder'] = []
    for path in sorted(ROLES.glob('*.json')):
        require(om_kit._owned(path, False), 'Untrusted role record.')
        seat = json.loads(path.read_bytes())
        if seat.get('role') == 'lead':
            project = seat['project']
            require(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', project), 'Invalid seat project.')
            folder = Path(state['home']) / 'worktrees' / project / 'lead'
            old, new = 'orca/ce-lead', ('os/lead' if project == 'os' else 'os/' + project + '-lead')
            require(seat['worktree'] == str(folder) and folder.resolve() == folder, 'Unexpected lead path.')
            if not exists(folder):
                require(seat.get('state') in ('parked', 'retired', 'unstarted') and not seat.get('pending')
                        and not seat.get('terminal') and seat['branch'] == old, 'Unproved missing lead folder.')
                state['records_without_folder'].append(project)
                state['edits'].append(str(path))
                continue
            require(seat['branch'] == old == git(state, folder, 'branch', '--show-current'), 'Unexpected lead branch.')
            require(not git(state, folder, 'branch', '--list', new), 'Lead branch already exists.')
            state['branches'].append([str(folder), old, new])
        state['edits'].append(str(path))
    for path in (OLD / 'browser.json', OLD / 'browser-download-cap.json',
                 Path('/home/ce-hermes/.hermes/cron/jobs.json')):
        if exists(path):
            state['edits'].append(str(path))
    for path in Path('/etc/ce-edge/door.d').glob('*.json'):
        require(om_kit._owned(path, False), 'Unexpected door entry.')
        if '/run/ce-browser-api/ui-tls.sock' in path.read_text():
            state['edits'].append(str(path))


def branch(state, folder, old, new):
    current = git(state, folder, 'branch', '--show-current')
    if current != new:
        require(current == old, 'Unexpected current lead branch.')
        git(state, folder, 'branch', '-m', old, new)
    require(git(state, folder, 'branch', '--show-current') == new, 'Lead branch readback failed.')


def edit(state, source):
    """Change known settings fields only. No substitution in arbitrary saved text."""
    path = Path(managed_name(source))
    info, raw = om_manage.read_regular_stable(path, require_single_link=True)
    require(info is not None and path.resolve() == path, 'Missing or unsafe settings file.')
    data = json.loads(raw)
    if path.parent.name == 'roles':
        for folder, old, new in state['branches']:
            if data.get('worktree') == folder:
                require(data['branch'] in (old, new), 'Role branch changed.')
                data['branch'] = new
        for key in ('worktree', 'cwd', 'path'):
            if isinstance(data.get(key), str) and 'ce-dev-analysts' not in data[key]:
                for a, b, *_ in state['moves']:
                    if data[key] == a or data[key].startswith(a + '/'):
                        data[key] = b + data[key][len(a):]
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
    if data != json.loads(raw):
        om_manage.atomic(path, json.dumps(data, indent=2) + '\n', stat.S_IMODE(info.st_mode))
        os.chown(path, info.st_uid, info.st_gid, follow_symlinks=False)


def restore(state):
    with (BASE / 'before.tar').open('rb') as stream:
        require(hashlib.file_digest(stream, 'sha256').hexdigest() == state['backup'], 'Backup changed.')
    files = set(state['originals'] + state['edits'] + ['/var/lib/ce-dev/install-files.json'])
    run('tar', '--acls', '--xattrs', '--numeric-owner', '-xpf', BASE / 'before.tar', '-C', '/',
        '--', *(name.lstrip('/') for name in sorted(files)))
    for link, key in ((BIN, 'entry'), (LINK, 'alias')):
        if key in state:
            require(not exists(link) or link.is_symlink(), 'Command path occupied.')
            temp = link.with_name('.rollback-' + str(time.time_ns()))
            temp.symlink_to(state[key])
            os.replace(temp, link)
    require(records(state['home'], Path('/var/lib/ce-dev')) == state['records'], 'Saved records changed.')


def back(state):
    if 'reversing' not in state:
        state['reversing'] = list(state.get('attempted', ()))
        save(state, 'back', 'pending')
    attempted = set(state['reversing'])
    if 'install' in attempted:
        units = dict(state['units'])
        if 'start' in attempted:
            once(state, 'back-stop', lambda: control('stop', [units[u] for u in state['active']]))
        if 'enable' in attempted:
            once(state, 'back-disable', lambda: control('disable', [units[u] for u in state['enabled']]))
        active = Path('/usr/local/lib/om')
        if exists(active):
            checked_dir(active)
            active.rename(active.with_name('.os-return-' + str(time.time_ns())))
    if 'mount' in attempted:
        control('stop', [u for u in dict(state['units']).values() if u.endswith('.mount')])
        require(not os.path.ismount(state['download_mount'][1]), 'New Downloads mount is still busy.')
    if 'compatibility' in attempted:
        for link, target in ((OLD / 'neighbour.json', NEW / 'neighbour.json'),
                             (Path('/run/ce-secrets'), Path('/run/om-secrets'))):
            if link.is_symlink() and os.readlink(link) == str(target):
                link.unlink()
        if exists(OLD) and exists(NEW):
            OLD.rmdir()
        Path('/etc/tmpfiles.d/om-neighbour.conf').unlink(missing_ok=True)
    for folder, old, new in reversed(state['branches']):
        if 'branch:' + folder in attempted:
            once(state, 'back-branch:' + folder, lambda: branch(state, folder, new, old))
    for a, b, *ident in reversed(state['moves']):
        if 'move:' + a in attempted:
            once(state, 'back-move:' + a, lambda: rename(Path(b), Path(a), *ident))
    for kind, old, new, number in reversed(state['accounts']):
        if kind + ':' + old in attempted:
            once(state, 'back-' + kind + ':' + old, lambda: account_move(kind, new, old, number))
    if 'files' in attempted or any(step.startswith('edit:') for step in attempted):
        once(state, 'back-restore', lambda: restore(state))
    if 'agents' in attempted:
        once(state, 'back-agents', lambda: move_agents.main(state, 'back'))
    if 'access' in attempted:
        original = BASE / 'original-sshd'
        if exists(original):
            om_manage.atomic(SSH, original.read_text(), stat.S_IMODE(original.stat().st_mode))
        for dest in state['targets'] if 'files' in attempted else [b for a, b in state['access']]:
            path = Path(dest)
            if exists(path):
                require(om_kit._owned(path, False), 'Unsafe new configuration during reversal.')
                path.unlink()
        check_access()
        run('systemctl', 'daemon-reload')
        run(BIN, 'host', 'update', 'integrity')
    if 'stop' in attempted:
        control('enable', state['enabled'])
        control('start', state['active'])
        if 'download_mount' in state:
            require(os.path.ismount(state['download_mount'][0]), 'Original Downloads mount missing.')
    save(state, 'back', 'done')
    # Keep a distinct record and backup for each attempt, including a second forward run.
    suffix = str(time.time_ns())
    JOURNAL.rename(BASE / ('returned-' + suffix + '.json'))
    if exists(BASE / 'before.tar'):
        (BASE / 'before.tar').rename(BASE / ('before-' + suffix + '.tar'))


def today():
    return datetime.datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    option = parser.add_mutually_exclusive_group()
    option.add_argument('--back', action='store_true')
    option.add_argument('--prove-access', action='store_true')
    option.add_argument('--continue', dest='resume', action='store_true')
    args = parser.parse_args()
    os.umask(0o077)
    proof = identity()
    with contextlib.ExitStack() as stack:
        lock = os.open(BASE, os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, lock)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        hold()
        if exists(JOURNAL):
            state = json.loads(JOURNAL.read_bytes())
            require(state['commit'] == proof['commit'], 'Finish the original move with its original checked copy.')
        else:
            require(not (args.back or args.prove_access or args.resume), 'No move in progress.')
            state = preflight(proof)
        if args.back:
            back(state)
            return
        require('reversing' not in state, 'Finish --back first.')
        if args.resume:
            require(state.get('approved') == today(), 'Owner approval must be renewed today.')
            forward(state, proof)
            return
        require(os.environ.get('SUDO_USER') == state['owner'], 'Use the owner login.')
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


if __name__ == '__main__':
    main()
