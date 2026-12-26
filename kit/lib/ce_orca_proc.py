"""Neutral shared systemd, cgroup, and native Orca process inspection helpers.

"""
from __future__ import annotations

import os
import pathlib
import re
import stat
import subprocess
import time

import ce_admin_store as st
import ce_core as c

PROC = pathlib.Path('/proc')
CGROUP = pathlib.Path('/sys/fs/cgroup')
MAX_CGROUPS = 4096
MAX_PROCESSES = 4096
UUID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z')
SOFT = (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError, st.StoreError,
        subprocess.SubprocessError)
PROVIDER_FLAGS = {
    'claude': frozenset({'--model', '--effort', '--name', '--resume', '--session-id', '--settings',
                         '--autocompact', '--dangerously-skip-permissions'}),
    'codex': frozenset({'--model', '--config', '-c', '--dangerously-bypass-approvals-and-sandbox',
                        '--no-daemon', '--no-alt-screen'}),
    'hermes': frozenset({'--profile', '--tui', '--resume', '--query'}),
}


class Unknown(ValueError):
    """CE could not read this state. It is never absence, emptiness, success or an exit.

    The one typed result of the Orca maintenance read boundaries. Each consumer maps it to busy,
    hold, refuse or 'not readable', never to empty, absent, succeeded or exited."""


class Hold(ValueError):
    """Fixed condition only: no native text, command, prompt or secret in errors."""


def cgroup_tree(root, *, missing_ok) -> set:
    """Every PID in a cgroup tree, read completely, or Unknown.

    Only absence is positive: a missing root when ``missing_ok``, or a child group removed while
    reading (the kernel removes a cgroup only when it is empty). A group that cannot be listed,
    lacks its cgroup.procs or holds a malformed PID makes the whole census unknown."""
    root, pids, groups, pending = pathlib.Path(root), set(), 0, [pathlib.Path(root)]
    while pending:
        group = pending.pop()
        groups += 1
        if groups > MAX_CGROUPS:
            raise Unknown('The Orca process group is too large to read completely.')
        try:
            with os.scandir(group) as listing:
                entries = list(listing)
        except FileNotFoundError:
            if group == root and not missing_ok:
                raise Unknown('The Orca process group ' + str(group) + ' is missing.') from None
            continue
        except OSError as error:
            raise Unknown('OS cannot list the Orca process group ' + str(group) + ' (' + type(error).__name__ + ').') from None
        if 'cgroup.procs' not in {entry.name for entry in entries}:
            raise Unknown('The Orca process group ' + str(group) + ' has no process list.')
        try:
            text = (group / 'cgroup.procs').read_text()
        except FileNotFoundError:
            continue                     # removed while reading: it was empty
        except OSError as error:
            raise Unknown('OS cannot read the processes of ' + str(group) + ' (' + type(error).__name__ + ').') from None
        try:
            listed = [int(word) for word in text.split()]
        except ValueError:
            raise Unknown('The process list of ' + str(group) + ' is malformed.') from None
        if any(pid <= 0 for pid in listed):
            raise Unknown('The process list of ' + str(group) + ' names an impossible PID.')
        pids.update(listed)
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    pending.append(group / entry.name)
            except OSError as error:
                raise Unknown('OS cannot inspect ' + str(group / entry.name) + ' (' + type(error).__name__ + ').') from None
    return pids


def cgroup_pids(control_group, *, cgroup=None) -> set:
    """PIDs in a systemd ControlGroup; a group that does not exist holds none."""
    return cgroup_tree(pathlib.Path(CGROUP if cgroup is None else cgroup) / str(control_group).lstrip('/'), missing_ok=True)


def proc_stat(pid, proc=None) -> str | None:
    """A process's /proc stat text; None only when that process no longer exists, otherwise Unknown."""
    path = pathlib.Path(PROC if proc is None else proc) / str(pid) / 'stat'
    try:
        return path.read_bytes().decode('utf-8', 'replace')
    except (FileNotFoundError, ProcessLookupError):
        return None
    except OSError as error:
        raise Unknown('OS cannot read the state of process ' + str(pid) + ' (' + type(error).__name__ + ').') from None


def _service(*, timeout=20, stdin=None) -> dict:
    """orca-serve's systemd facts, or {} when systemd did not answer."""
    rc, out = c.capture(['systemctl', 'show', 'orca-serve.service', '-p', 'InvocationID', '-p', 'ActiveState',
                         '-p', 'MainPID', '-p', 'ControlGroup', '-p', 'KillMode'],
                        timeout=timeout, stdin=stdin)
    return dict(line.split('=', 1) for line in out.splitlines() if '=' in line) if rc == 0 else {}


def orca_service_group(deadline=None) -> tuple[int, str] | None:
    """(MainPID, ControlGroup) of active orca-serve.service, or None when down/unreadable."""
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining < 0.001:
            return None
        facts = _service(timeout=min(5.0, remaining), stdin=subprocess.DEVNULL)
    else:
        facts = _service()
    main = str(facts.get('MainPID', ''))
    cg = facts.get('ControlGroup')
    if (facts.get('ActiveState') != 'active' or not main.isdecimal() or int(main) <= 1
            or not isinstance(cg, str) or not cg.startswith('/') or '\n' in cg or '\0' in cg or '..' in cg.split('/')):
        return None
    return int(main), cg


def in_orca_service_group(pid, control_group, *, proc=None) -> bool:
    """Exact v2 ControlGroup membership for a process; child groups, outside groups and unreadable fail closed."""
    if (type(pid) is not int or pid <= 1
            or not isinstance(control_group, str) or not control_group.startswith('/')
            or '\n' in control_group or '\0' in control_group or '..' in control_group.split('/')):
        return False
    try:
        text = (pathlib.Path(PROC if proc is None else proc) / str(pid) / 'cgroup').read_text()
    except (OSError, ValueError):
        return False
    expected = '0::' + control_group
    return any(line == expected for line in text.splitlines())


def same_orca_service_group(pid, main_pid, *, proc=None) -> bool:
    """Exact v2 ControlGroup equality with `main_pid`'s orca-serve.service cgroup (no dbus/systemctl needed)."""
    if type(pid) is not int or pid <= 1 or type(main_pid) is not int or main_pid <= 1:
        return False
    try:
        text = (pathlib.Path(PROC if proc is None else proc) / str(main_pid) / 'cgroup').read_text()
    except (OSError, ValueError):
        return False
    cgs = [line[3:] for line in text.splitlines() if line.startswith('0::')]
    if len(cgs) != 1:
        return False
    cg = cgs[0]
    if not cg.startswith('/') or not cg.endswith('/orca-serve.service') or '..' in cg.split('/'):
        return False
    return in_orca_service_group(pid, cg, proc=proc)


def descends_from(pid, ancestor, *, proc=None) -> bool:
    """True when `pid` equals or descends from `ancestor` within 64 parent hops; unreadable fails closed."""
    if type(pid) is not int or pid <= 1 or type(ancestor) is not int or ancestor <= 1:
        return False
    cur, seen, proc_root = pid, set(), pathlib.Path(PROC if proc is None else proc)
    for _ in range(64):
        if cur == ancestor:
            return True
        if cur <= 1 or cur in seen:
            return False
        seen.add(cur)
        try:
            text = (proc_root / str(cur) / 'stat').read_text()
            cur = int(text.rsplit(')', 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            return False
    return False


def profile_database_paths() -> list[pathlib.Path]:
    """Active Orca profile database files (SQLite + WAL/SHM, or legacy orca-data.json)."""
    import ce_orca
    active = ce_orca.profile_path(None)
    if active.name == 'profile-state.db':
        return [active, active.with_name('profile-state.db-wal'), active.with_name('profile-state.db-shm')]
    return [active]


def _snapshot_db_targets(targets) -> dict[pathlib.Path, tuple[int, int]]:
    inodes = {}
    for raw in targets:
        path = pathlib.Path(raw)
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        except OSError as error:
            raise Unknown('OS cannot inspect Orca database ' + str(path) + ' (' + type(error).__name__ + ').') from None
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise Unknown('Orca database path ' + str(path) + ' is not a regular file.')
        inodes[path] = (info.st_dev, info.st_ino)
    if not inodes:
        raise Unknown('Orca profile database could not be found.')
    return inodes


def open_database_holders(paths=None, *, proc=None) -> set[int]:
    """PIDs with Orca's profile database open; unreadable /proc or fd raises Unknown (fail-closed)."""
    try:
        targets = list(profile_database_paths() if paths is None else paths)
    except SOFT as error:
        raise Unknown('Orca profile database path could not be resolved (' + type(error).__name__ + ').') from None
    before = _snapshot_db_targets(targets)
    wanted = set(before.values())
    proc_root = pathlib.Path(PROC if proc is None else proc)
    try:
        with os.scandir(proc_root) as listing:
            entries = [e for e in listing if e.name.isdecimal()]
    except OSError as error:
        raise Unknown('OS cannot list processes (' + type(error).__name__ + ').') from None
    holders = set()
    for entry in entries:
        fd_dir = proc_root / entry.name / 'fd'
        try:
            with os.scandir(fd_dir) as fds:
                fd_entries = list(fds)
        except (FileNotFoundError, ProcessLookupError):
            if (proc_root / entry.name).exists():
                raise Unknown('Process ' + entry.name + ' open files could not be read.') from None
            continue
        except OSError as error:
            raise Unknown('OS cannot inspect process ' + entry.name + ' (' + type(error).__name__ + ').') from None
        for fd_entry in fd_entries:
            try:
                info = os.stat(fd_entry.path)
            except (FileNotFoundError, ProcessLookupError):
                continue
            except OSError as error:
                raise Unknown('OS cannot stat open file of process ' + entry.name + ' (' + type(error).__name__ + ').') from None
            if (info.st_dev, info.st_ino) in wanted:
                holders.add(int(entry.name))
    if _snapshot_db_targets(targets) != before:
        raise Unknown('Orca profile database changed during inspection.')
    return holders


def database_open(paths=None, *, proc=None) -> bool:
    """True when any process holds Orca's profile database open OR inspection is incomplete."""
    try:
        return bool(open_database_holders(paths, proc=proc))
    except (Unknown, *SOFT):
        return True


def _start(pid, proc=None) -> int | None:
    """A process's start time (clock ticks since boot), None only when it no longer exists. Anything else
    (an unreadable or malformed stat) raises: it proves neither presence nor absence."""
    try:
        text = (pathlib.Path(PROC if proc is None else proc) / str(pid) / 'stat').read_text()
    except (FileNotFoundError, ProcessLookupError):
        return None
    try:
        return int(text.rsplit(')', 1)[1].split()[19])
    except (IndexError, ValueError):
        raise ValueError('Unreadable process start time for ' + str(pid)) from None


def _processes(control_group, *, cgroup=None, proc=None) -> dict | None:
    """{pid: start time} of every process in orca-serve's cgroup tree, {} for none, None when unreadable."""
    if not control_group:
        return {}
    try:
        pids = cgroup_pids(control_group, cgroup=cgroup)
        out = {str(pid): start for pid in sorted(pids) if (start := _start(pid, proc=proc)) is not None}
    except SOFT:
        return None
    return out if len(out) <= MAX_PROCESSES else None


def _session(item):
    value = item.get('session')
    if item.get('agent') == 'hermes':
        from ce_roles_thin import HERMES_SESSION
        valid = isinstance(value, str) and HERMES_SESSION.fullmatch(value)
    else:
        valid = isinstance(value, str) and UUID.fullmatch(value)
    if not valid:
        raise Hold('session_invalid')
    return value


def session_file(item, *, home=c.HOME, owner=None):
    """Metadata only, with no-follow traversal and exact provider-session filename."""
    session = _session(item)
    path, home = pathlib.Path(item.get('session_file') or ''), pathlib.Path(home)
    if (not path.is_absolute() or home not in path.parents or '..' in path.parts or len(str(path)) > 512
            or session not in path.name or path.suffix not in ('.jsonl', '.json', '.db', '.sqlite')):
        raise Hold('session_file_invalid')
    owner = c.uidgid()[0] if owner is None else owner
    directory = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for name in path.parts[1:-1]:
            following = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
            os.close(directory)
            directory = following
            info = os.fstat(directory)
            if info.st_uid not in (0, owner) or info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX:
                raise Hold('session_parent_untrusted')
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != owner or info.st_mode & 0o022:
                raise Hold('session_file_untrusted')
        finally:
            os.close(fd)
    except OSError:
        raise Hold('session_file_unavailable') from None
    finally:
        os.close(directory)
    return True


class Native:
    """Neutral native process inspection for Orca resume."""

    @staticmethod
    def process(item, processes=None, *, proc=None, window=None, check_session=None, extra_flags=()):
        """Join the native handle to one provider executable and an open session file.

        Inspect only the terminal locator from environ; argv is transient data,
        never recorded. No transcript is opened, imported or returned.
        """
        import ce_roles_thin as ce_roles
        proc_root = pathlib.Path(proc) if proc is not None else PROC
        if processes is None:
            if window is not None:
                processes = window._processes(window._service().get('ControlGroup'))
            else:
                processes = _processes(_service().get('ControlGroup'))
        if processes is None:
            raise Hold('process_inventory_unknown')
        uid = c.uidgid()[0]
        launcher = ce_roles.agent_executable(item['agent'])
        codex = item['agent'] == 'codex'
        if codex:
            from ce_coordinator_launch import Refused, codex_runtime_paths

            try:
                _, expected = codex_runtime_paths(launcher)
            except Refused:
                raise Hold('codex_binary_unknown') from None
        else:
            expected = pathlib.Path(launcher).resolve(strict=True)
        matches = []
        for pid, started in processes.items():
            path = proc_root / str(pid)
            try:
                if path.stat().st_uid != uid:
                    continue
                executable = path / 'exe'
                same_executable = (executable.samefile(expected) if codex
                                   else executable.resolve(strict=True) == expected)
                if not same_executable:
                    continue
                if os.readlink(path / 'cwd') != item['worktree']:
                    continue
                with (path / 'environ').open('rb') as stream:
                    raw = stream.read(1024 * 1024 + 1)
                if len(raw) > 1024 * 1024:
                    raise Hold('process_environment_oversize')
                locators = [value for value in raw.split(b'\0') if value.startswith(b'ORCA_TERMINAL_HANDLE=')]
                del raw
                if locators != [b'ORCA_TERMINAL_HANDLE=' + item['handle'].encode()]:
                    continue
                args = (path / 'cmdline').read_bytes()[:65537].split(b'\0')
                args = [os.fsdecode(word) for word in args if word]
                observed_flags = [word.partition('=')[0] for word in args[1:] if word.startswith('--') or word == '-c']
                if any(flag not in PROVIDER_FLAGS[item['agent']] and flag not in extra_flags for flag in observed_flags):
                    raise Hold('existing_provider_flags_unsupported')
                def option(name):
                    found = [word.split('=', 1)[1] if '=' in word else args[n + 1]
                             for n, word in enumerate(args) if word == name or word.startswith(name + '=')]
                    if len(found) > 1:
                        raise Hold('provider_arguments_ambiguous')
                    return found[0] if found else None
                session = option('--resume') or option('--session-id')
                files = []
                for link in (path / 'fd').iterdir():
                    try:
                        target = os.readlink(link)
                    except FileNotFoundError:
                        continue
                    match = re.search(r'([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.jsonl\Z', target)
                    if match and ('/projects/' in target or '/sessions/' in target):
                        files.append((match[1], target))
                if session:
                    files = [value for value in files if value[0] == session]
                files = sorted(set(files))
                if len(files) != 1:
                    raise Hold('session_file_ambiguous')
                session, filename = files[0]
                candidate = dict(item, session=session, session_file=filename)
                (check_session or session_file)(candidate)
                cur_start = window._start(pid) if window is not None else _start(pid, proc=proc_root)
                if cur_start != started:
                    raise Hold('provider_process_changed')
                info = os.stat(filename, follow_symlinks=False)
                matches.append({'session': session, 'session_file': filename,
                    'process': {'pid': int(pid), 'start_ticks': str(started)},
                    'file_identity': {'device': info.st_dev, 'inode': info.st_ino},
                    'model': option('--model'), 'effort': option('--effort'), 'provider_flags': observed_flags})
            except (FileNotFoundError, ProcessLookupError):
                continue
            except (OSError, ValueError, IndexError):
                raise Hold('provider_process_unavailable') from None
        if len(matches) != 1:
            raise Hold('provider_process_not_unique')
        return matches[0]
