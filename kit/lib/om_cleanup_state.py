"""Root-owned readers of role reservations, presentation bindings and Pod 0.22's open objectives.

What remains of the removed cleanup engine's state module: the readers other code still calls. The ordinary
worktree CLI reads role reservations and the presentation sync reads its bindings through this file's two
command words; the lead-park check reads Pod 0.22's open objectives (open_objectives). Nothing here changes
anything.
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys

if __name__ == '__main__':
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import om_core as c


def role_reservations(project):
    """Read the role owner's unconditional keeps, including parked roles.

    This root read is also used by the ordinary worktree CLI. Failure to read
    the reservation registry is a refusal, never evidence that it is empty.
    """
    from om_roles_thin import RoleRecords
    if project not in c.config()['repos']:
        raise ValueError('Role reservation project is not registered.')
    parent = c.HOME / 'worktrees' / project
    result = {}
    for row in RoleRecords().reserved():
        path, role = row.get('worktree'), row.get('role')
        if not isinstance(path, str) or not path or not isinstance(role, str) or not role:
            raise ValueError('A reserved role record has no worktree or role.')
        where = pathlib.Path(path)
        if where.parent == parent:
            result[str(where)] = 'reserved ' + role + ' worktree'
    return result


def lineage_roots(rows):
    """Worktrees of the non-retired top-level role bindings, shared by every cleanup producer.

    A project's lead is parented across repositories to the Director (the `director` record). Only that
    protected top-level role binding can terminate that foreign ancestor chain.
    """
    return [row['worktree'] for row in rows
            if row.get('role') == 'director' and row.get('state') != 'retired']


def role_snapshot(project):
    """Keep exact recorded branches as well as paths; a display name proves neither."""
    from om_roles_thin import RoleRecords
    roles = role_reservations(project)
    branches = {}
    rows = RoleRecords().rows()
    for row in rows:
        if row.get('worktree') in roles:
            branch = row.get('branch')
            if not isinstance(branch, str) or not branch or branch.startswith('-'):
                raise ValueError('Reserved role branch identity is unavailable.')
            branches[branch] = roles[row['worktree']]
    return {'roles': roles, 'branches': branches, 'lineage_roots': lineage_roots(rows)}


def presentation_records(project, *, store=None):
    """Small presentation bindings from OS's own records; never transcripts or authority.

    Pod is not asked: its 0.21 list placed each objective's worktrees by lifecycle (closed, working, waiting for
    j3w1); Pod 0.22's list names open objectives only, one worktree each, and no lifecycle."""
    import om_admin_store as st
    from om_roles_thin import RoleRecords
    if project not in c.config()['repos']:
        raise ValueError('Presentation project is not registered.')
    store = store or st.Store()
    roles = RoleRecords(store).rows()
    operations = store.list(strict=True)
    lead = next((row for row in roles if row['role'] == 'lead' and row.get('project') == project
                 and row.get('state') != 'retired'), None)
    records = {}
    for op in sorted(operations, key=lambda row: (row.get('created_at', ''), row['id'])):
        if op.get('capability') not in ('pod.objective.start', 'pod.objective.continue'):
            continue
        pod, args = op.get('pod') or {}, op.get('args') or {}
        if pod.get('project') != project or not pod.get('worktree'):
            continue
        path = pod['worktree']
        current = records.setdefault(path, {'project': project, 'worktree': path, 'role': 'coordinator'})
        subject = pod.get('task_title') or args.get('title') or args.get('objective')
        if subject:
            current['title'] = ' '.join(str(subject).split())[:120]
        issue = pod.get('issue') or args.get('issue')
        if issue is not None:
            current['issue'] = issue
        terminal = ((pod.get('links') or {}).get('terminal') or {}).get('handle')
        if terminal:
            current['terminal'] = terminal
        if lead:
            records[path]['parent'] = 'path:' + lead['worktree']
    for row in roles:
        if row.get('project') == project and row.get('state') != 'retired':
            records[row['worktree']] = {k: row[k] for k in
                ('role', 'project', 'worktree', 'terminal', 'state', 'parent') if k in row}
            if row['role'] == 'lead':
                from om_roles_thin import resolve_lead_parent
                info = resolve_lead_parent(project)
                records[row['worktree']]['parent'] = ('path:' + info['path']) if info['path'] else None
    return {'records': list(records.values())}


def open_objectives(project, *, native=None, rows=None):
    """Pod 0.22's open objectives of one registered repository, as om_pod_reads rows (`pod status --all --json`).

    Pod lists open objectives only, so an empty answer says none is open in this repository, and only when Pod
    answered and could read every objective log of it. Anything else raises ValueError (om_pod_reads.Problem
    is one), never an empty list."""
    import om_hermes_broker as hb
    import om_pod_reads
    from om_admin_fam_pod import Native
    repository = hb.canonical_origin_repository(project)
    if repository is None:
        raise ValueError('The origin of the canonical checkout of ' + project + ' is unreadable.')
    return om_pod_reads.listed((native or Native(project)).pod_objectives() if rows is None else rows, repository)


_ENVIRON_LIMIT = 1024 * 1024


def _parse_proc_stat(raw: bytes) -> tuple[int, int, int]:
    """Return (ppid, sid, tty_nr) from one /proc/<pid>/stat byte line, or raise ValueError."""
    if b')' not in raw:
        raise ValueError('malformed stat')
    fields = raw.rsplit(b')', 1)[1].split()
    if len(fields) < 5:
        raise ValueError('incomplete stat')
    return int(fields[1]), int(fields[3]), int(fields[4])


def terminal_cwds(*, proc=pathlib.Path('/proc'), owner_uid=None):
    """Read verified local Orca pane process cwds for the owner's processes.

    Runs as root so Yama ptrace_scope=1 does not hide sibling owner pane cwds.
    Tracks each pane's direct processes plus their descendant lineage and controlling
    session/TTY jobs (even when a child clears its environment). Fails closed if an
    owner process's stat, environ or cwd is unreadable or exceeds the read bound.
    Returns ``{'terminals': {handle: [{'pane': pane_key_or_none, 'cwd': cwd}, ...]}}``.
    """
    uid = c.uidgid()[0] if owner_uid is None else owner_uid
    procs = {}
    children = {}
    try:
        with os.scandir(proc) as listing:
            pid_entries = [item for item in listing if item.name.isdigit()]
    except OSError as exc:
        raise ValueError('Cannot inspect /proc for Orca terminal cwds: ' + str(exc)) from None
    for item in pid_entries:
        pid = int(item.name)
        try:
            st = os.stat(item.path)
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError as exc:
            raise ValueError('Cannot stat process ' + item.name + ': ' + str(exc)) from None
        try:
            stat_bytes = pathlib.Path(item.path, 'stat').read_bytes()
            ppid, sid, tty_nr = _parse_proc_stat(stat_bytes)
        except (FileNotFoundError, ProcessLookupError):
            continue
        except (OSError, ValueError) as exc:
            raise ValueError('Cannot read stat for process ' + item.name + ': ' + str(exc)) from None
        handle = None
        pane = None
        if st.st_uid == uid:
            env_path = os.path.join(item.path, 'environ')
            try:
                with open(env_path, 'rb') as stream:
                    raw = stream.read(_ENVIRON_LIMIT + 1)
            except (FileNotFoundError, ProcessLookupError):
                continue
            except OSError as exc:
                raise ValueError('Cannot read environ for process ' + item.name + ': ' + str(exc)) from None
            if len(raw) > _ENVIRON_LIMIT:
                raise ValueError('Process ' + item.name + ' environ exceeds read limit')
            words = raw.split(b'\0')
            handles = [w[len(b'ORCA_TERMINAL_HANDLE='):].decode('utf-8', 'strict')
                       for w in words if w.startswith(b'ORCA_TERMINAL_HANDLE=')]
            panes = [w[len(b'ORCA_PANE_KEY='):].decode('utf-8', 'strict')
                     for w in words if w.startswith(b'ORCA_PANE_KEY=')]
            handle = handles[0] if len(handles) == 1 and handles[0] else None
            pane = panes[0] if len(panes) == 1 and panes[0] else None
        procs[pid] = {'path': item.path, 'ppid': ppid, 'sid': sid, 'tty_nr': tty_nr, 'handle': handle, 'pane': pane}
        children.setdefault(ppid, []).append(pid)

    by_tty = {}
    by_sid = {}
    for pid, info in procs.items():
        if info['tty_nr'] != 0:
            by_tty.setdefault(info['tty_nr'], []).append(pid)
        if info['sid'] > 0:
            by_sid.setdefault(info['sid'], []).append(pid)

    entries = {}
    cwd_cache = {}
    for seed_pid, info in procs.items():
        handle = info['handle']
        if not handle:
            continue
        pane = info['pane']
        visited = set()
        stack = [seed_pid]
        if info['tty_nr'] != 0:
            stack.extend(by_tty.get(info['tty_nr'], ()))
        if info['sid'] == seed_pid:
            stack.extend(by_sid.get(seed_pid, ()))
        while stack:
            cur = stack.pop()
            if cur in visited or cur not in procs:
                continue
            visited.add(cur)
            if cur not in cwd_cache:
                try:
                    cwd = os.readlink(os.path.join(procs[cur]['path'], 'cwd'))
                except (FileNotFoundError, ProcessLookupError):
                    cwd_cache[cur] = None
                except OSError as exc:
                    raise ValueError('Cannot read cwd for process ' + str(cur) + ': ' + str(exc)) from None
                else:
                    if not isinstance(cwd, str) or not cwd.startswith('/'):
                        raise ValueError('Process ' + str(cur) + ' has an unreadable cwd')
                    cwd_cache[cur] = cwd
            if cwd_cache[cur] is not None:
                entries.setdefault(handle, set()).add((pane, cwd_cache[cur]))
            stack.extend(children.get(cur, ()))

    return {
        'terminals': {
            handle: [{'pane': pane, 'cwd': cwd} for pane, cwd in sorted(pairs, key=lambda pair: (pair[0] or '', pair[1]))]
            for handle, pairs in sorted(entries.items())
        }
    }


def _matches_target(raw: str, targets: set[str]) -> bool:
    if not raw.startswith('/'):
        return False
    norm = os.path.normpath(raw.removesuffix(' (deleted)'))
    return any(norm == t or norm.startswith(t + os.sep) for t in targets)


def folder_procs(target: str, *, proc=pathlib.Path('/proc'), exclude_pids=()):
    """Live non-zombie processes holding cwd, root, exe, fd, mmap or Unix socket inside `target`.

    Reuses the fail-closed maps, net/unix and start_time PID-reuse checks from om_retention.
    """
    if not isinstance(target, str) or not target.startswith('/'):
        raise ValueError('Folder process target must be an absolute path.')
    targets = {os.path.normpath(target)}
    try:
        targets.add(os.path.normpath(str(pathlib.Path(target).resolve())))
    except OSError:
        pass
    proc_root = pathlib.Path(proc)
    skip, holders, networks, socket_held = {os.getpid(), *(int(p) for p in exclude_pids)}, [], set(), False
    try:
        with os.scandir(proc_root) as listing:
            entries = [item for item in listing if item.name.isdigit()]
    except OSError as exc:
        raise ValueError('Cannot inspect /proc for folder processes: ' + str(exc)) from None
    for item in entries:
        pid = int(item.name)
        if pid in skip:
            continue
        pdir = pathlib.Path(item.path)
        try:
            stamp = (pdir / 'stat').read_text().rsplit(')', 1)[1].split()
            if not stamp or stamp[0] in ('Z', 'X', 'x'):
                continue
            start_time = stamp[19] if len(stamp) > 19 else ''
            if not start_time:
                raise ValueError('incomplete stat')
            net_ino = (pdir / 'ns/net').stat().st_ino
            if net_ino not in networks:
                sockets = (pdir / 'net/unix').read_text().splitlines()
                if not sockets or not sockets[0].startswith('Num'):
                    raise ValueError('incomplete net/unix inventory')
                for line in sockets[1:]:
                    fields = line.split(None, 7)
                    if len(fields) < 7:
                        raise ValueError('malformed net/unix row')
                    if len(fields) == 8 and _matches_target(fields[7], targets):
                        socket_held = True
                networks.add(net_ino)
            with os.scandir(pdir / 'fd') as fds:
                fd_links = [pathlib.Path(fd.path) for fd in fds]
            matched = False
            for link in (pdir / 'cwd', pdir / 'root'):
                if _matches_target(os.readlink(link), targets):
                    matched = True
                    break
            if not matched:
                for link in (pdir / 'exe', *fd_links):
                    try:
                        raw = os.readlink(link)
                    except (FileNotFoundError, ProcessLookupError):
                        continue
                    if _matches_target(raw, targets):
                        matched = True
                        break
            if not matched:
                for line in (pdir / 'maps').read_text().splitlines():
                    fields = line.split(None, 5)
                    if len(fields) == 6:
                        raw_map = fields[5].replace('\\012', '\n')
                        if _matches_target(raw_map, targets):
                            matched = True
                            break
            after = (pdir / 'stat').read_text().rsplit(')', 1)[1].split()
            if (after[19] if len(after) > 19 else '') != start_time:
                raise ValueError('process identity changed during inspection')
            if matched:
                holders.append(pid)
        except (FileNotFoundError, ProcessLookupError):
            # Confirm the process actually exited; otherwise fail closed.
            try:
                cur = (pdir / 'stat').read_text().rsplit(')', 1)[1].split()
                if cur and cur[0] not in ('Z', 'X', 'x'):
                    raise ValueError('Cannot read metadata for live process ' + item.name) from None
            except (FileNotFoundError, ProcessLookupError):
                continue
            except OSError as exc:
                raise ValueError('Cannot confirm exit of process ' + item.name + ': ' + str(exc)) from None
        except (OSError, ValueError, IndexError) as exc:
            raise ValueError('Cannot inspect process ' + item.name + ': ' + str(exc)) from None
    return {'pids': sorted(holders), 'socket_held': socket_held}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    c.require_host(c.HOSTS['dev'], root=True)
    if len(argv) == 2 and argv[0] == 'role-reservations':
        result = role_snapshot(argv[1])
    elif len(argv) == 2 and argv[0] == 'presentation':
        result = presentation_records(argv[1])
    elif len(argv) == 1 and argv[0] == 'terminal-cwds':
        result = terminal_cwds()
    elif len(argv) == 2 and argv[0] == 'folder-procs':
        result = folder_procs(argv[1])
    else:
        raise ValueError('usage: om_cleanup_state.py role-reservations|presentation|terminal-cwds|folder-procs [ARG]')
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        print('Role and presentation records unavailable: ' + str(error), file=sys.stderr)
        sys.exit(1)
