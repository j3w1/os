"""Canonical Git worktrees; no implicit deletion, reset or branch removal.

The refusals are the point of this module: a worktree holds unpushed work, so a
dirty tree, a tree whose state cannot be read, a symlinked worktree and a
symlinked canonical root are all refused, and there is no force option anywhere.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import pathlib
import stat
import subprocess
import unicodedata

from ce_core import HOME, REPO, INSTALLED, capture, config, name, pod_bin, require_host, require_owner, run, take_apply
from ce_dev.model import Refused
from ce_dev.style import echo

ACTIONS = ('add', 'list', 'remove')


def roots(repo: str):
    """(canonical clone, worktree parent) for a registered repository.

    Both are refused as symlinks: ~/dev and ~/worktrees are root-owned 0755 so an
    agent cannot invent a project, and a symlink there would move the whole
    operation somewhere else.
    """
    root, parent = HOME / 'dev' / repo, HOME / 'worktrees' / repo
    if root.is_symlink() or parent.is_symlink():
        raise ValueError('Canonical roots must not be symlinks.')
    return root, parent


def registered(repo: str) -> str:
    r = name(repo, REPO)
    if r not in config()['repos']:
        raise ValueError('Repository not registered.')
    return r


def entries(porcelain: str) -> list:
    """`git worktree list --porcelain` as one dict per worktree (path, head, branch, flags)."""
    out, cur = [], {}
    for line in porcelain.splitlines() + ['']:
        if not line.strip():
            if cur:
                out.append(cur)
            cur = {}
            continue
        key, _, value = line.partition(' ')
        cur[key] = value or True
    return out


def render(repo: str, root: pathlib.Path, rows: list) -> str:
    """The worktrees of one project as an aligned table, the canonical clone first.

    STATE is read, never assumed: `git status` that does not answer is `unknown`, as in
    `remove`, and a branch already contained in main says `merged` so cleanup is visible."""
    table = []
    default_rc, default = capture(['git', '-C', str(root), 'symbolic-ref', 'refs/remotes/origin/HEAD'])
    default = default.strip() if not default_rc and default.startswith('refs/remotes/origin/') else None
    for w in rows:
        path = pathlib.Path(str(w.get('worktree', '')))
        branch = str(w.get('branch', '')).removeprefix('refs/heads/') or ('(detached)' if w.get('detached') else '-')
        rc, dirty = capture(['git', '-C', str(path), 'status', '--porcelain'])
        state = 'missing' if w.get('prunable') else 'unknown' if rc else 'dirty' if dirty else 'clean'
        if (state == 'clean' and path != root and branch not in ('-', '(detached)')
                and default and capture(['git', '-C', str(root), 'merge-base', '--is-ancestor',
                                         str(w.get('HEAD')), default])[0] == 0):
            state = 'clean, merged'
        task = '(canonical)' if path == root else path.name
        table.append((task, branch, str(w.get('HEAD', ''))[:12], state))
    head = ('TASK', 'BRANCH', 'HEAD', 'STATE')
    widths = [max(len(r[i]) for r in table + [head]) for i in range(4)]
    line = lambda r: '  '.join(r[i].ljust(widths[i]) for i in range(4)).rstrip()
    where = lambda p: str(p).replace(str(HOME), '~', 1)
    return '\n'.join(['Worktrees of ' + repo] + ['  ' + line(head)] + ['  ' + line(r) for r in table]
                     + ['', 'The canonical clone is ' + where(root) + '; each task is '
                        + where(HOME / 'worktrees' / repo) + '/TASK.',
                        'Merged is ancestry against local origin default tracking state; apply refreshes and verifies it.'])


def list_(repo: str) -> int:
    r = registered(repo)
    root, _ = roots(r)
    rc, porcelain = capture(['git', '-C', str(root), 'worktree', 'list', '--porcelain'])
    if rc:
        raise ValueError('Cannot list the worktrees of ' + r + ': ' + (porcelain or 'git exit ' + str(rc)))
    echo(render(r, root, entries(porcelain)))
    return 0


def explicit_branch(root: pathlib.Path, requested: str) -> str:
    """Return one literal branch name accepted by this repository's Git.

    ``check-ref-format --branch`` deliberately expands previous-checkout shorthand
    such as ``@{-1}``.  That is useful at a prompt but not in a plan whose printed
    branch must be the branch Git creates, so require Git's answer to be byte-for-
    byte the requested name.  The small pre-check keeps option-looking, control and
    line-boundary strings away from Git's option parser; Git owns every other naming rule.
    """
    has_line_boundary = bool(requested) and requested.splitlines() != [requested]
    if (requested.startswith('-') or has_line_boundary
            or any(unicodedata.category(char) == 'Cc' for char in requested)):
        raise ValueError('Unsafe Git branch name: ' + repr(requested))
    root_rc, root_detail = capture(['git', '-C', str(root), 'rev-parse', '--git-dir'])
    if root_rc:
        detail = ': ' + root_detail if root_detail else ' (Git exit ' + str(root_rc) + ')'
        raise ValueError('Cannot inspect canonical Git repository while validating branch'
                         + detail)
    rc, validated = capture(['git', '-C', str(root), 'check-ref-format', '--branch', requested])
    if rc:
        detail = ': ' + validated if validated else ' (Git exit ' + str(rc) + ')'
        raise ValueError('Invalid Git branch name: ' + repr(requested) + detail)
    if validated != requested:
        raise ValueError('Git branch shorthand is not allowed; name the literal branch: '
                         + repr(validated))
    return requested


def assert_not_role(repo, dest):
    """Only the root-owned role registry can release a reserved role path."""
    rc, raw = capture(['sudo', '-n', '/usr/bin/python3', '-I',
                       str(INSTALLED / 'lib/ce_cleanup_state.py'), 'role-reservations', repo])
    try:
        result = json.loads(raw) if rc == 0 else None
        roles = result['roles'] if isinstance(result, dict) else None
        if not isinstance(roles, dict) or any(not isinstance(k, str) or not isinstance(v, str)
                                               for k, v in roles.items()):
            raise ValueError
    except (ValueError, KeyError):
        raise ValueError('Role reservations could not be checked; no worktree was removed.') from None
    if str(dest) in roles:
        raise ValueError('kept: ' + roles[str(dest)] + '. Only the owner can explicitly retire this role.')


_JOB_RECORD_LIMIT = 4 * 1024 * 1024
_RELEASE_JOB_TERMINAL_STATES = frozenset({'passed', 'failed', 'interrupted', 'held'})


def _path_matches(candidate: str, dest: pathlib.Path) -> bool:
    if not isinstance(candidate, str) or not candidate.startswith('/'):
        return False
    cands = {os.path.normpath(candidate)}
    try:
        cands.add(os.path.normpath(str(pathlib.Path(candidate).resolve())))
    except OSError:
        pass
    targets = {os.path.normpath(str(dest))}
    try:
        targets.add(os.path.normpath(str(dest.resolve())))
    except OSError:
        pass
    return any(
        cand == target or cand.startswith(target + os.sep)
        for cand in cands
        for target in targets
    )


def _release_job_holders(dest: pathlib.Path) -> list[str]:
    import ce_pod_reads as pod_reads
    import ce_release_jobs as jobs

    holders: list[str] = []
    for kind in jobs.KINDS:
        directory = jobs._directory(kind)
        if directory.parent.is_symlink() or directory.is_symlink():
            raise ValueError(f'Release job directory ({kind}) is a symlink; no worktree was removed.')
        try:
            with os.scandir(directory) as listing:
                items = sorted(listing, key=lambda item: item.name)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ValueError(f'Release job records ({kind}) could not be read ({exc}); no worktree was removed.') from None
        for item in items:
            if item.name.startswith('.') or not item.name.endswith('.json'):
                continue
            try:
                fd = os.open(item.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                try:
                    st = os.fstat(fd)
                    if not stat.S_ISREG(st.st_mode):
                        raise ValueError('not a regular file')
                    if st.st_size > _JOB_RECORD_LIMIT:
                        raise ValueError('oversized record')
                except Exception:
                    os.close(fd)
                    raise
                with os.fdopen(fd, 'rb') as stream:
                    raw = stream.read(_JOB_RECORD_LIMIT + 1)
                if len(raw) > _JOB_RECORD_LIMIT:
                    raise ValueError('oversized record')
                record = pod_reads.loads(raw.decode('utf-8'))
            except (OSError, UnicodeDecodeError, ValueError):
                raise ValueError(
                    f'Release job record {item.name} ({kind}) could not be read; no worktree was removed.'
                ) from None
            worktree = record.get('worktree') if isinstance(record, dict) else None
            known_states = frozenset(jobs.PENDING) | _RELEASE_JOB_TERMINAL_STATES
            if (not isinstance(record, dict)
                    or not isinstance(record.get('id'), str) or not record['id']
                    or record.get('kind') != kind
                    or not isinstance(record.get('state'), str) or record['state'] not in known_states
                    or (worktree is not None and (not isinstance(worktree, str) or not worktree.startswith('/')))
                    or (kind in ('focus', 'gate') and record['state'] in jobs.PENDING and worktree is None)):
                raise ValueError(
                    f'Release job record {item.name} ({kind}) is malformed; no worktree was removed.'
                )
            if (record['state'] in jobs.PENDING
                    and worktree is not None
                    and _path_matches(worktree, dest)):
                holders.append(f"release {kind} job {record['id']} ({record['state']})")
    return holders


def _canonical_pod_env(*, pod_state_home: str | None = None, xdg_state_home: str | None = None) -> dict[str, str]:
    from ce_orca_names import local_orca_env

    env = local_orca_env()
    env.pop('POD_STATE_HOME', None)
    env.pop('POD_CONFIG_HOME', None)
    env['HOME'] = str(HOME)
    env['XDG_CONFIG_HOME'] = str(HOME / '.config')
    env['XDG_STATE_HOME'] = xdg_state_home if xdg_state_home is not None else str(HOME / '.local/state')
    if pod_state_home is not None:
        env['POD_STATE_HOME'] = pod_state_home
    return env


def _caller_alt_pod_env() -> dict[str, str] | None:
    canonical_root = os.path.normpath(str(HOME / '.local/state/pod'))
    if 'POD_STATE_HOME' in os.environ:
        raw = os.environ['POD_STATE_HOME']
        if not raw or not raw.startswith('/') or any(ord(ch) < 32 for ch in raw):
            raise ValueError('Caller POD_STATE_HOME is invalid; no worktree was removed.')
        if os.path.normpath(raw) != canonical_root:
            return _canonical_pod_env(pod_state_home=raw)
        return None
    if 'XDG_STATE_HOME' in os.environ:
        raw = os.environ['XDG_STATE_HOME']
        if not raw or not raw.startswith('/') or any(ord(ch) < 32 for ch in raw):
            raise ValueError('Caller XDG_STATE_HOME is invalid; no worktree was removed.')
        if os.path.normpath(os.path.join(raw, 'pod')) != canonical_root:
            return _canonical_pod_env(xdg_state_home=raw)
    return None


def _run_pod_all(env: dict[str, str] | None = None) -> tuple[int, str]:
    run_env = _canonical_pod_env() if env is None else env
    try:
        proc = subprocess.run(
            [pod_bin(), 'status', '--all', '--json'],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
            env=run_env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f'Pod objectives could not be read ({exc}); no worktree was removed.') from None
    return proc.returncode, proc.stdout


def _pod_objective_holders(dest: pathlib.Path, *, pod_runner=None) -> list[str]:
    import ce_pod_reads as pod_reads

    envs = [_canonical_pod_env()]
    alt_env = _caller_alt_pod_env()
    if alt_env is not None:
        envs.append(alt_env)
    holders: list[str] = []
    seen: set[str] = set()
    for env in envs:
        rc, out = _run_pod_all(env) if pod_runner is None else pod_runner(env)
        try:
            rows = pod_reads.objectives(rc, out)
        except (pod_reads.Problem, ValueError, TypeError) as exc:
            raise ValueError(f'Pod objectives could not be read ({exc}); no worktree was removed.') from None
        for row in rows:
            if row.problem is not None:
                raise ValueError(
                    f'Pod objective {row.objective} ({row.repository}) could not be read ({row.problem}); '
                    'no worktree was removed.'
                )
            if row.worktree and _path_matches(row.worktree, dest):
                label = f'open Pod objective {row.objective} ({row.repository})'
                if label not in seen:
                    seen.add(label)
                    holders.append(label)
    return holders


def _run_orca_terminals() -> dict:
    from ce_orca_names import ORCA_SNAPSHOT_LIMIT, local_orca_env

    cmd = ['orca-ide', 'terminal', 'list', '--environment', 'local',
           '--limit', str(ORCA_SNAPSHOT_LIMIT), '--json']
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
            env=local_orca_env(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f'Orca terminal list could not be read ({exc}); no worktree was removed.') from None
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or '').strip()[:160]
        raise ValueError(
            'Orca terminal list could not be read'
            + (f': {detail}' if detail else f' (exit {proc.returncode})')
            + '; no worktree was removed.'
        )
    try:
        reply = json.loads(proc.stdout)
    except ValueError:
        raise ValueError('Orca terminal list returned invalid JSON; no worktree was removed.') from None
    if not isinstance(reply, dict) or reply.get('ok') is not True or not isinstance(reply.get('result'), dict):
        raise ValueError('Orca terminal list was not accepted; no worktree was removed.')
    return reply['result']


def _run_orca_terminal_cwds() -> dict[str, list[dict]]:
    rc, raw = capture(['sudo', '-n', '/usr/bin/python3', '-I',
                       str(INSTALLED / 'lib/ce_cleanup_state.py'), 'terminal-cwds'])
    try:
        result = json.loads(raw) if rc == 0 else None
        terminals = result['terminals'] if isinstance(result, dict) else None
        if not isinstance(terminals, dict):
            raise ValueError
        for handle, procs in terminals.items():
            if not isinstance(handle, str) or not handle or not isinstance(procs, list):
                raise ValueError
            for item in procs:
                if (not isinstance(item, dict)
                        or (item.get('pane') is not None and not isinstance(item.get('pane'), str))
                        or not isinstance(item.get('cwd'), str) or not item['cwd'].startswith('/')):
                    raise ValueError
    except (ValueError, KeyError):
        raise ValueError('Orca terminal process cwds could not be verified; no worktree was removed.') from None
    return terminals


def _orca_terminal_holders(dest: pathlib.Path, *, orca_runner=None, cwd_runner=None) -> list[str]:
    from ce_admin_fam_pod import complete_local_scope, is_processless_disconnected_terminal

    result = _run_orca_terminals() if orca_runner is None else orca_runner()
    rows = result.get('terminals') if isinstance(result, dict) else None
    if (not isinstance(rows, list)
            or result.get('truncated') is not False
            or result.get('nextCursor') is not None
            or type(result.get('totalCount')) is not int
            or result['totalCount'] != len(rows)
            or not complete_local_scope(result.get('hostScope') or {})):
        raise ValueError('Orca terminal list is incomplete or truncated; no worktree was removed.')
    seen_handles: set[str] = set()
    holders: list[str] = []
    need_cwd_check: list[dict] = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('Orca terminal list contains a malformed row; no worktree was removed.')
        host = row.get('executionHostId')
        if host is not None:
            if not isinstance(host, str) or not host:
                raise ValueError('Orca terminal list contains a malformed host; no worktree was removed.')
            if host != 'local':
                continue
        handle = row.get('handle')
        connected = row.get('connected')
        orphaned = row.get('orphaned')
        worktree_path = row.get('worktreePath')
        cwd = row.get('cwd')
        tab_id = row.get('tabId')
        leaf_id = row.get('leafId')
        if (not isinstance(handle, str) or not handle or handle in seen_handles
                or type(connected) is not bool
                or (orphaned is not None and type(orphaned) is not bool)
                or (worktree_path is not None and not isinstance(worktree_path, str))
                or (cwd is not None and not isinstance(cwd, str))
                or (tab_id is not None and not isinstance(tab_id, str))
                or (leaf_id is not None and not isinstance(leaf_id, str))):
            raise ValueError('Orca terminal list contains a malformed local terminal row; no worktree was removed.')
        seen_handles.add(handle)
        if ({'ptyId', 'incarnationId', 'writable', 'verdict'}.issubset(row)
                and is_processless_disconnected_terminal(row)
                and (worktree_path in (None, '') or worktree_path.startswith('/'))
                and (cwd in (None, '') or cwd.startswith('/'))):
            continue
        if ((worktree_path is not None and not worktree_path.startswith('/'))
                or (cwd is not None and not cwd.startswith('/'))):
            raise ValueError('Orca terminal list contains a malformed local terminal row; no worktree was removed.')
        if not connected and not row.get('ptyId') and not row.get('incarnationId'):
            raise ValueError(
                'Orca terminal list contains a contradictory disconnected terminal row; no worktree was removed.'
            )
        if ((worktree_path is not None and _path_matches(worktree_path, dest))
                or (cwd is not None and _path_matches(cwd, dest))):
            agent = row.get('agentIdentity')
            label = f'live Orca terminal {handle}'
            if isinstance(agent, str) and agent.strip():
                label += f' ({agent.strip()[:40]})'
            holders.append(label)
        else:
            need_cwd_check.append(row)
    if need_cwd_check:
        try:
            cwd_map = _run_orca_terminal_cwds() if cwd_runner is None else cwd_runner()
        except ValueError:
            if holders:
                return holders
            raise
        unverified: list[str] = []
        for row in need_cwd_check:
            handle = row['handle']
            tab_id, leaf_id = row.get('tabId'), row.get('leafId')
            expected_pane = f'{tab_id}:{leaf_id}' if (tab_id and leaf_id) else None
            procs = cwd_map.get(handle)
            matched = [
                item['cwd'] for item in (procs if isinstance(procs, list) else ())
                if expected_pane is None or item.get('pane') == expected_pane
            ]
            if not matched:
                unverified.append(handle)
                continue
            if any(_path_matches(proc_cwd, dest) for proc_cwd in matched):
                agent = row.get('agentIdentity')
                label = f'live Orca terminal {handle}'
                if isinstance(agent, str) and agent.strip():
                    label += f' ({agent.strip()[:40]}, cwd)'
                else:
                    label += ' (cwd)'
                holders.append(label)
        if unverified and not holders:
            raise ValueError(
                'Live Orca terminal process cwd could not be verified for '
                + ', '.join(unverified[:5]) + '; no worktree was removed.'
            )
    return holders


_ORCA_AGENT_STATES = frozenset({'working', 'blocked', 'waiting', 'done'})
_FINISHED_REPEAT = 'finished Orca session '


def _run_orca_agents() -> dict:
    import ce_pod_reads as pod_reads
    from ce_orca_names import local_orca_env

    cmd = ['orca-ide', 'agent', 'list', '--environment', 'local', '--json']
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
            env=local_orca_env(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f'Orca agent list could not be read ({exc}); no worktree was removed.') from None
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or '').strip()[:160]
        raise ValueError(
            'Orca agent list could not be read'
            + (f': {detail}' if detail else f' (exit {proc.returncode})')
            + '; no worktree was removed.'
        )
    try:
        reply = pod_reads.loads(proc.stdout)
    except ValueError:
        raise ValueError('Orca agent list returned invalid JSON; no worktree was removed.') from None
    if not isinstance(reply, dict) or reply.get('ok') is not True or not isinstance(reply.get('result'), dict):
        raise ValueError('Orca agent list was not accepted; no worktree was removed.')
    return reply['result']


def _orca_agent_holders(dest: pathlib.Path, *, agent_runner=None) -> list[str]:
    from ce_admin_fam_pod import complete_local_scope
    from ce_start_ready import _valid_inventory_paging

    result = _run_orca_agents() if agent_runner is None else agent_runner()
    rows = result.get('agents') if isinstance(result, dict) else None
    if (not isinstance(rows, list)
            or result.get('truncated') is not False
            or not complete_local_scope(result.get('hostScope') or {})
            or not _valid_inventory_paging(result, rows)):
        raise ValueError('Orca agent list is incomplete or truncated; no worktree was removed.')
    seen_sessions: dict[str, set[str]] = {}
    repeated_sessions: set[str] = set()
    unfinished_sessions: set[str] = set()
    holders: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('Orca agent list contains a malformed row; no worktree was removed.')
        host = row.get('hostId')
        if not isinstance(host, str) or not host:
            raise ValueError('Orca agent list contains a malformed host; no worktree was removed.')
        if host != 'local':
            continue
        kind = row.get('kind')
        state = row.get('state')
        session_id = row.get('orcaSessionId')
        worktree_id = row.get('worktreeId')
        worktree_path = row.get('worktreePath')
        if (not isinstance(kind, str) or not kind
                or not isinstance(state, str) or state not in _ORCA_AGENT_STATES
                or (session_id is not None and (not isinstance(session_id, str) or not session_id))
                or ('worktreeId' not in row and 'worktreePath' not in row)
                or (worktree_id is not None and not isinstance(worktree_id, str))
                or (worktree_path is not None and not isinstance(worktree_path, str))):
            raise ValueError('Orca agent list contains a malformed local agent row; no worktree was removed.')
        candidate_paths: list[str] = []
        if worktree_id is not None:
            repo_part, sep, rest = worktree_id.partition('::')
            wt_part = rest.split('::workspace:', 1)[0]
            if not repo_part or not sep or not wt_part.startswith('/'):
                raise ValueError('Orca agent list contains a malformed local agent row; no worktree was removed.')
            candidate_paths.append(wt_part)
        if worktree_path is not None:
            if not worktree_path.startswith('/'):
                raise ValueError('Orca agent list contains a malformed local agent row; no worktree was removed.')
            candidate_paths.append(worktree_path)
        repeated = session_id is not None and session_id in seen_sessions
        if session_id is not None:
            # A restart can list one session twice. Rows that agree on one worktree protect only that one.
            named = {os.path.realpath(path) for path in candidate_paths}
            if repeated and (len(named) != 1 or named != seen_sessions[session_id]):
                raise ValueError(
                    'Orca agent list contains a duplicate local session without one agreed worktree; '
                    'no worktree was removed.'
                )
            seen_sessions[session_id] = named
            if repeated:
                repeated_sessions.add(session_id)
            if state != 'done':
                unfinished_sessions.add(session_id)
        if kind == 'terminal' and state == 'done':
            continue
        if any(_path_matches(path, dest) for path in candidate_paths):
            agent = row.get('agent')
            details = [part for part in (
                agent.strip()[:40] if isinstance(agent, str) and agent.strip() else None,
                state,
            ) if part]
            sid_label = f' {session_id}' if session_id is not None else ''
            suffix = f" ({', '.join(details)})" if details else ''
            holders.append(f'live Orca {kind} agent{sid_label}{suffix}')
    holders.extend(
        f'{_FINISHED_REPEAT}{session_id} (listed more than once)'
        for session_id in sorted(repeated_sessions - unfinished_sessions)
        if any(_path_matches(path, dest) for path in seen_sessions[session_id])
    )
    return list(dict.fromkeys(holders))


@contextlib.contextmanager
def _release_admission_locks():
    """Serialize removal with focus/gate release-job admission locks."""
    import ce_release_jobs as jobs

    fds: list[int] = []
    try:
        for kind in ('focus', 'gate'):
            directory = jobs._directory(kind)
            if directory.parent.is_symlink() or directory.is_symlink():
                raise ValueError(f'Release job directory ({kind}) is a symlink; no worktree was removed.')
            try:
                directory.mkdir(parents=True, exist_ok=True, mode=0o700)
                fd = os.open(directory / 'start.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            except OSError as exc:
                raise ValueError(
                    f'Release admission lock ({kind}) could not be opened ({exc}); no worktree was removed.'
                ) from None
            fds.append(fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError(
                    f'Another detached {kind} start is being admitted; no worktree was removed.'
                ) from None
            except OSError as exc:
                raise ValueError(
                    f'Release admission lock ({kind}) could not be acquired ({exc}); no worktree was removed.'
                ) from None
        yield
    finally:
        for fd in reversed(fds):
            try:
                os.close(fd)
            except OSError:
                pass


def _pod_state_homes() -> list[pathlib.Path]:
    """Canonical Pod state home plus any differing validated caller Pod state home."""
    homes: dict[str, pathlib.Path] = {}
    canonical = HOME / '.local/state/pod'
    homes[os.path.normpath(str(canonical))] = canonical
    alt_env = _caller_alt_pod_env()
    if alt_env is not None:
        if 'POD_STATE_HOME' in alt_env:
            alt = pathlib.Path(alt_env['POD_STATE_HOME'])
        else:
            alt = pathlib.Path(alt_env['XDG_STATE_HOME']) / 'pod'
        homes[os.path.normpath(str(alt))] = alt
    return [homes[key] for key in sorted(homes)]


@contextlib.contextmanager
def _pod_checkout_locks(dest: pathlib.Path):
    """Hold Pod's per-checkout lock (`run-locks/checkout-<sha256(resolved)>.lock`) through removal."""
    if dest.is_symlink():
        raise ValueError('Refusing worktree symlink.')
    try:
        resolved = dest.resolve()
    except OSError as exc:
        raise ValueError(f'Pod checkout lock target could not be resolved ({exc}); no worktree was removed.') from None
    key = hashlib.sha256(os.fsencode(resolved)).hexdigest()
    fds: list[int] = []
    seen_inodes: set[tuple[int, int]] = set()
    try:
        for state_home in _pod_state_homes():
            lock_dir = state_home / 'run-locks'
            if state_home.is_symlink() or lock_dir.is_symlink():
                raise ValueError('Pod checkout lock directory is a symlink; no worktree was removed.')
            try:
                lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                dir_fd = os.open(lock_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
                try:
                    fd = os.open(
                        f'checkout-{key}.lock',
                        os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
                        0o600,
                        dir_fd=dir_fd,
                    )
                finally:
                    os.close(dir_fd)
                try:
                    st = os.fstat(fd)
                    if not stat.S_ISREG(st.st_mode):
                        raise ValueError('Pod checkout lock is not a regular file; no worktree was removed.')
                except Exception:
                    os.close(fd)
                    raise
            except OSError as exc:
                raise ValueError(
                    f'Pod checkout lock could not be opened ({exc}); no worktree was removed.'
                ) from None
            inode_key = (st.st_dev, st.st_ino)
            if inode_key in seen_inodes:
                os.close(fd)
                continue
            seen_inodes.add(inode_key)
            fds.append(fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError(
                    'A Pod command holds the checkout lock for this worktree; no worktree was removed.'
                ) from None
            except OSError as exc:
                raise ValueError(
                    f'Pod checkout lock could not be acquired ({exc}); no worktree was removed.'
                ) from None
        yield
    finally:
        for fd in reversed(fds):
            try:
                os.close(fd)
            except OSError:
                pass


def assert_not_in_use(dest: pathlib.Path, *, pod_runner=None, orca_runner=None, cwd_runner=None,
                      agent_runner=None) -> None:
    """Refuse removal when a release job, open Pod objective or live Orca terminal/agent still holds `dest`."""
    holders: list[str] = []
    unreadable: list[str] = []
    for check in (
        lambda: _release_job_holders(dest),
        lambda: _pod_objective_holders(dest, pod_runner=pod_runner),
        lambda: _orca_terminal_holders(dest, orca_runner=orca_runner, cwd_runner=cwd_runner),
        lambda: _orca_agent_holders(dest, agent_runner=agent_runner),
    ):
        try:
            holders.extend(check())
        except ValueError as exc:
            unreadable.append(str(exc))
    if holders:
        where = str(dest).replace(str(HOME), '~', 1)
        extra = (' Also: ' + ' '.join(unreadable)) if unreadable else ''
        step = 'End the holder first'
        if all(holder.startswith(_FINISHED_REPEAT) for holder in holders):
            step = 'It can be removed once Orca no longer lists that session more than once'
        raise ValueError(
            f'Worktree {where} is still in use by ' + '; '.join(holders)
            + f'. {step}; there is no override flag.' + extra
        )
    if unreadable:
        raise ValueError(' '.join(unreadable))


def plan(action: str, repo: str, task: str, base: str = 'main', branch: str | None = None,
         branch_prefix: str | None = None) -> list:
    """The exact git argv this operation would run, or a refusal.

    Returns None when `remove` has nothing to do, so an absent worktree is a
    quiet success rather than an error.
    """
    r = registered(repo)
    root, parent = roots(r)
    task = name(task)
    dest = parent / task
    if dest.is_symlink():
        raise ValueError('Refusing worktree symlink.')
    if action == 'add':
        if dest.exists():
            raise ValueError('Worktree path already exists; use list, never overwrite it.')
        if base.startswith('-') or '\n' in base:
            raise ValueError('Unsafe base ref.')
        if branch_prefix is not None:
            if not all(branch_prefix.split('/')):
                raise ValueError('Invalid Git branch prefix: empty namespace segment.')
            selected_branch = explicit_branch(root, branch_prefix + '/' + task)
        elif branch is not None:
            selected_branch = explicit_branch(root, branch)
        else:
            selected_branch = 'agent/' + task
        run(['git', '-C', str(root), 'rev-parse', '--verify', '--end-of-options', base + '^{commit}'],
            stdout=subprocess.DEVNULL)
        return ['git', '-C', str(root), 'worktree', 'add', '-b', selected_branch, str(dest), base]
    assert_not_role(r, dest)
    if not dest.exists():
        return None
    assert_not_in_use(dest)
    rc, state = capture(['git', '-C', str(dest), 'status', '--porcelain', '--untracked-files=all'])
    # A non-zero status means nobody knows what is in there. Treating an
    # unanswered question as clean is how uncommitted work disappears.
    if rc or state:
        raise ValueError('Dirty/uninspectable worktree; commit or preserve its data first. '
                         'No force-delete option.')
    return ['git', '-C', str(root), 'worktree', 'remove', str(dest)]


def execute(argv) -> None:
    """Run the planned git command. Git's own chatter ("Preparing worktree ...") is kept
    for a failure, where it is the evidence, and dropped on success, where the result
    line says the same thing in the kit's words."""
    try:
        run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except subprocess.CalledProcessError as e:
        if e.output:
            echo(str(e.output).rstrip())
        raise


def execute_checked(cmd) -> None:
    """Apply a planned worktree mutation only under the workspace contract."""
    import ce_project_contract as contract

    contract.enforce(contract.WORKTREE_MUTATION)
    execute(cmd)


def done(cmd) -> str:
    """The one line an applied add or remove ends with."""
    dest = str(cmd[-2] if cmd[3:5] == ['worktree', 'add'] else cmd[-1]).replace(str(HOME), '~', 1)
    if cmd[3:5] == ['worktree', 'add']:
        return ('✓ Created ' + dest + ' on branch ' + cmd[6] + ' from ' + cmd[-1] + '.\n  Work there: cd ' + dest)
    return '✓ Removed ' + dest + '. Its branch is kept; delete it yourself once it is merged.'


AGENT_PROCESS_NAMES = frozenset({'claude', 'codex', 'agy', 'antigravity', 'hermes', 'gemini'})
PLAIN_SESSIONS = ('ORDINARY LOGIN SESSION — PRIVILEGES NOT TESTED', 'UNCLASSIFIED SESSION')


def agent_ancestor(pid=None, *, proc=pathlib.Path('/proc'), limit=64) -> bool:
    """True when an agent provider (claude, codex, agy, ...) is this process or one of its ancestors.

    Reads the kernel's process tree: argv[0], argv[1] (a node wrapper such as codex.js) and the executable name of
    each ancestor. An ancestor that exits mid-walk ends the walk; it never makes a caller an agent."""
    import os
    pid = os.getpid() if pid is None else pid
    for _ in range(limit):
        if pid <= 1:
            return False
        base = proc / str(pid)
        try:
            argv = base.joinpath('cmdline').read_bytes().split(b'\0')[:2]
            ppid = int(base.joinpath('stat').read_text().rsplit(')', 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            return False
        names = [os.fsdecode(arg) for arg in argv if arg]
        try:
            names.append(os.readlink(base / 'exe'))
        except OSError:
            pass
        for item in names:
            name = pathlib.PurePath(item).name
            for suffix in ('.js', '.mjs', '.cjs'):
                name = name.removesuffix(suffix)
            if name in AGENT_PROCESS_NAMES:
                return True
        pid = ppid
    return False


def orca_agent_terminal(native=None) -> bool:
    """True when Orca reports an agent identity for this process's terminal; an unanswered lookup says nothing."""
    import os
    import ce_coordinator_launch as launch
    handle = os.environ.get('ORCA_TERMINAL_HANDLE')
    if not isinstance(handle, str) or not launch.HANDLE.fullmatch(handle):
        return False
    try:
        term = launch._local_call(native, 'terminal', 'show', '--terminal', handle).get('terminal')
    except Exception:  # noqa: BLE001 - local process signals still decide; see caller_context
        return False
    return isinstance(term, dict) and bool(term.get('agentIdentity'))


def agent_signal(*, orca=False, native=None) -> bool:
    """Any sign that an agent, not j3w1 typing, runs this command: an agent provider among the ancestors or, in
    Orca, the terminal's agent identity. Agent environment variables are not used: a tmux server started from an
    agent shell would hand them to j3w1's own panes."""
    return agent_ancestor() or (orca and orca_agent_terminal(native))


def caller_context(native=None) -> str:
    """'owner shell', 'orca agent' or 'unrecognised'.

    The kernel cgroup comes first, the same classification the owner-request endpoint and the context probe use: an
    Orca terminal runs in orca-serve's cgroup; an SSH login (a session scope) and an unconfined unclassified
    session such as a tmux pane (tmux-spawn-*.scope) are plain shells; a sandbox, Hermes or any confined context is
    unrecognised. An Orca terminal or plain shell with no agent signal is j3w1's own shell.
    An agent signal requires a verified Orca seat. An agent driving a shell it
    is not an ancestor of (tmux send-keys) shows no signal and cannot be told apart from j3w1 typing."""
    import os
    from ce_context import classify
    from ce_owner_requests import caller_facts
    facts = caller_facts(os.getpid(), os.getuid())
    orca = facts['who']['kind'] == 'orca-question'
    if not orca and classify(facts['cgroup'], facts['nnp'], os.getuid()) not in PLAIN_SESSIONS:
        return 'unrecognised'
    if not agent_signal(orca=orca, native=native):
        return 'owner shell'
    return 'orca agent' if orca else 'unrecognised'


def verified_seat(native=None) -> tuple:
    """(role, worktree) of this Orca agent terminal: 'director', 'lead' or 'coordinator'.

    The kernel cgroup (caller_context) proves an Orca terminal and an agent signal says an agent runs. The seat itself comes from this process's
    inherited ORCA_TERMINAL_HANDLE/ORCA_PANE_KEY (analyst_pane_matches reads /proc/self/environ): Orca must show
    that live local pane and a protected record must bind that terminal to the seat (the verified Director check
    for the Director, root's standing-role and Pod-start records via ce_cleanup_state for a lead or Pod
    coordinator, the live launch receipt for a direct coordinator). That catches mistaken or stale identities; it
    does not exclude a hostile same-uid process that copies another seat's pane keys. The result only selects
    Orca parent metadata, which any agent can already choose with --parent. Anything unproved raises."""
    import os
    import ce_coordinator_launch as launch
    from ce_orca_names import ORCA_SNAPSHOT_LIMIT
    from ce_roles_thin import placement
    handle = os.environ.get('ORCA_TERMINAL_HANDLE')
    if not isinstance(handle, str) or not launch.HANDLE.fullmatch(handle):
        raise ValueError('This process names no Orca terminal.')
    term = launch._local_call(native, 'terminal', 'show', '--terminal', handle).get('terminal')
    binding = launch.analyst_terminal_binding(term)
    if (binding['handle'] != handle or not term.get('agentIdentity')
            or not launch.analyst_pane_matches(launch.PROC / str(os.getpid()), binding)):
        raise ValueError('This process is not the shown live Orca agent pane.')
    path = binding['worktreePath']
    if path == placement('director')['worktree']:
        launch._verified_director_caller(native)
        return 'director', path
    project, _ = launch.direct_worktree(path)
    rows = launch._read_standing_roles(project)
    for role in ('lead', 'coordinator'):
        matches = [row for row in rows if row.get('role') == role and row.get('worktree') == path
                   and row.get('terminal') == handle and (role != 'lead' or row.get('state') == 'running')]
        if len(matches) == 1:
            return role, path
    inventory = launch._local_call(native, 'worktree', 'ps', '--limit', str(ORCA_SNAPSHOT_LIMIT))
    tree, where = launch.coordinator_workspace(term, inventory)
    if (tree is not None and where is not None and tree.get('unverifiableTerminalCount') in (None, 0)
            and launch.read_coordinator_launch(term, where) is not None):
        return 'coordinator', path
    raise ValueError('No protected record binds this terminal to a lead, coordinator or Director seat.')


def project_lead(project) -> str:
    """The target project's reserved lead worktree from root's standing-role records."""
    import ce_coordinator_launch as launch
    leads = [row for row in launch._read_standing_roles(project)
             if row.get('role') == 'lead' and row.get('project') == project and row.get('state') != 'retired'
             and isinstance(row.get('worktree'), str)]
    if len(leads) != 1:
        raise ValueError('The target project has no single reserved lead.')
    return leads[0]['worktree']


def default_parent(project, *, standing_lead=False, native=None) -> tuple:
    """(Orca parent selector or None, origin) for an add that names neither --parent nor --no-parent.

    Ordinary tasks use the target project's reserved lead. The standing lead uses the Director.
    Unrecognised callers or unresolved parents are refused before Git creates anything."""
    import ce_orca_names as metadata
    try:
        context = caller_context(native)
    except Exception:  # noqa: BLE001 - an unreadable caller is never an owner shell
        context = 'unrecognised'
    try:
        if context == 'owner shell':
            role = 'owner shell'
        elif context == 'orca agent':
            role, _ = verified_seat(native)
        else:
            raise ValueError('Not an Orca agent terminal.')
        if standing_lead:
            if role not in ('owner shell', 'director'):
                raise ValueError('The caller cannot prepare a standing lead worktree.')
            from ce_roles_thin import placement
            where = placement('director')['worktree']
        else:
            where = project_lead(project)
        selector = metadata.validate_parent(project, 'path:' + where, expected_path=where)
    except Exception:  # noqa: BLE001 - any failed proof refuses; it never falls back to no parent
        if standing_lead:
            raise ValueError('A standing lead worktree requires an owner shell or verified Director '
                             'and the exact Orca Director parent.') from None
        raise ValueError(metadata.PARENT_REFUSAL) from None
    if standing_lead:
        return selector, 'standing lead: Director'
    origin = {'lead': 'lead: project lead', 'director': 'Director: project lead',
              'coordinator': 'coordinator: project lead', 'owner shell': 'owner shell: project lead'}
    return selector, origin[role]


def require_parent_override(project):
    try:
        if caller_context() == 'orca agent':
            role, worktree = verified_seat()
            if role == 'lead' and worktree == project_lead(project):
                return
    except Exception:  # noqa: BLE001 - an unreadable seat cannot grant the override
        pass
    raise ValueError('Only the verified lead of the target project may use --parent or --no-parent. '
                     'No worktree was created.\nfix: omit the override or ask the project lead to create the task.')


# Git completed successfully; only the separate Orca metadata step needs repair.
# Callers must still verify the exact Git identity before using this outcome.
CREATED_METADATA_PENDING = 4


def _check_issue_overlap(project, task, after, base):
    import ce_priority
    import ce_work_overlap as overlap
    from ce_core import OWNER

    issue = overlap.task_issue(task) if project == overlap.PROJECT else None
    if after is not None:
        if issue is None:
            raise ValueError('--after requires an os issue task.')
        from ce_start_ready import StartReadyEnv, StartReadyRefused, _verify_dev_os_lead

        try:
            _verify_dev_os_lead(StartReadyEnv())
        except StartReadyRefused as exc:
            raise ValueError(exc.message) from None
    if issue is None:
        return
    repo = f'{OWNER}/{project}'
    row = ce_priority.read_issue(repo, issue)
    if row is None or row.get('state') != 'OPEN':
        raise ValueError(f'Could not verify #{issue} is open. Use the surviving issue for folded work.')
    if ((project == 'os' and ce_priority.hold_or_wait_labels(row.get('labels', ())))
            or (set(ce_priority.label_names(row)) & {'on-hold:j3w1', 'parked'})):
        raise ValueError(f'Issue #{issue} is on hold.')
    if blocker := overlap.install_blocker(row, lambda: overlap.shipped_issues(roots(project)[0], repo)):
        raise ValueError(f'Issue #{issue} is {blocker}.')
    pin = None
    if after is not None:
        predecessor = ce_priority.read_issue(repo, after)
        if after == issue or not predecessor or predecessor.get('state') != 'OPEN':
            raise ValueError(f'A distinct open issue is required for the code dependency #{after}.')
        pin = overlap.reviewed_dependency(after)
        if base not in ('main', pin['head']):
            raise ValueError(f'The exact reviewed head for #{after} changed or does not match BASE.')
    paths = overlap.declared_paths(row.get('body'))
    if paths:
        from ce_start_ready import StartReadyEnv, StartReadyRefused, _list_open_github_issues

        try:
            issues = _list_open_github_issues(StartReadyEnv(repo_slug=repo, project=project))
        except StartReadyRefused as exc:
            raise ValueError(exc.message) from None
        tasks = overlap.open_task_paths(*roots(project),
                                        issue_bodies={item['number']: item.get('body') for item in issues})
        conflict = overlap.start_conflict(paths, tasks, sequenced_after=after)
        if conflict:
            raise ValueError(f'Issue #{issue} {conflict}.')
    return pin['head'] if pin else None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog='omctl tasks', description=__doc__.splitlines()[0])
    ap.add_argument('action', choices=ACTIONS)
    ap.add_argument('repo')
    ap.add_argument('task', nargs='?')
    ap.add_argument('base', nargs='?', default='main')
    branches = ap.add_mutually_exclusive_group()
    branches.add_argument('--branch', help='literal Git branch to create (add only)')
    branches.add_argument('--branch-prefix', help='Git namespace prepended to TASK (add only)')
    parents = ap.add_mutually_exclusive_group()
    parents.add_argument('--parent', help='Override the inferred Orca parent with an exact selector (add only)')
    parents.add_argument('--no-parent', action='store_true',
                         help="Explicit top-level work for the target project's verified lead (add only)")
    ap.add_argument('--display-name', help='OS display name for the new Orca worktree (add only)')
    ap.add_argument('--after', type=int, help=argparse.SUPPRESS)
    argv, applied = take_apply(argv)
    a = ap.parse_args(argv)
    a.apply = applied
    require_host('forge', root=False)
    require_owner()
    if a.action != 'add' and (a.branch is not None or a.branch_prefix is not None):
        ap.error('--branch and --branch-prefix are valid only with add')
    if a.action != 'add' and (a.parent is not None or a.no_parent or a.display_name is not None):
        ap.error('--parent, --no-parent and --display-name are valid only with add')
    if a.after is not None and (a.action != 'add' or not 1 <= a.after <= 9_999_999):
        ap.error('--after needs a positive issue number and is valid only with add')
    if a.action == 'list':
        return list_(a.repo)
    parent, origin = None, 'owner shell'
    standing_lead = False
    import ce_orca_names as metadata
    from ce_owner_requests import text as _check_text
    try:
        if a.action == 'add':
            project = registered(a.repo)
            if a.no_parent or a.parent is not None:
                require_parent_override(project)
                parent = metadata.validate_parent(project, a.parent)
            if a.display_name is not None:
                _check_text(a.display_name, 160)
        cmd = plan(a.action, a.repo, a.task, a.base, a.branch, a.branch_prefix)
        if a.action == 'add':
            reviewed = _check_issue_overlap(project, a.task, a.after, a.base)
            if reviewed:
                cmd[-1] = reviewed
        standing_lead = a.action == 'add' and a.task == 'lead' and cmd[6] == 'orca/ce-lead'
        if standing_lead:
            if a.parent is not None or a.no_parent:
                raise ValueError('The standing lead worktree uses the Director parent.')
            if a.display_name is not None and a.display_name != metadata.lead_label(project):
                raise ValueError('Use the standard lead name ' + metadata.lead_label(project) + '.')
            parent, origin = default_parent(project, standing_lead=True)
        elif a.action == 'add' and a.parent is None and not a.no_parent:
            parent, origin = default_parent(project)
        elif a.action == 'add':
            origin = '--no-parent' if a.no_parent else '--parent'
    except ValueError as error:
        if a.action == 'add' and a.apply:
            # All creation validation is before execute(). Preserve the public
            # no-effect distinction; a later Git error remains an ordinary error.
            raise Refused(str(error)) from None
        raise
    if cmd is None:
        echo('Worktree path already absent. Nothing deleted.')
        return 0
    echo('PLAN: ' + ' '.join(cmd))
    display = a.display_name
    if standing_lead:
        display = metadata.lead_label(project)
    elif a.action == 'add' and display is None:
        issue_num = metadata.generic_issue_number(a.task)
        issue_title = metadata.fetch_issue_title(a.repo, issue_num) if issue_num is not None else None
        display = metadata.task_display_name(
            a.task, issue_title=issue_title, issue_number=issue_num,
        )    # `#N <short title>` for issue-N, else `Short job #N`
    if a.action == 'add':
        echo('Orca parent: ' + (parent or '(none)') + ' [' + origin + ']')
        if display is not None:
            echo('Orca name: ' + display + (' [default]' if a.display_name is None else ''))
    if a.apply:
        return _apply_worktree(cmd, a.repo, a.task, parent, display, a.no_parent)
    echo('Repeat with apply at the end to execute. Git branch and untracked files are never force-deleted.')
    return 0


def _apply_worktree(cmd, project, task, parent, display, no_parent=False):
    from ce_orca_names import created

    dest = HOME / 'worktrees' / project / task
    if cmd[3:5] == ['worktree', 'remove']:
        import ce_project_contract as contract

        contract.enforce(contract.WORKTREE_MUTATION)
        with _release_admission_locks(), _pod_checkout_locks(dest):
            assert_not_role(project, dest)
            rc, state = capture(['git', '-C', str(dest), 'status', '--porcelain', '--untracked-files=all'])
            if rc or state:
                raise ValueError('Dirty/uninspectable worktree; commit or preserve its data first. '
                                 'No force-delete option.')
            assert_not_in_use(dest)
            # Final mutation-boundary refresh: re-verify release jobs, Pod objectives,
            # live Orca terminals/cwds and live Orca agents immediately before git worktree remove.
            assert_not_in_use(dest)
            try:
                execute(cmd)
            except subprocess.CalledProcessError:
                rc, listed = capture(['git', '-C', cmd[2], 'worktree', 'list', '--porcelain'])
                lock = next((row.get('locked') for row in entries(listed if rc == 0 else '')
                             if row.get('worktree') == str(dest)), None)
                if lock is None:
                    raise
                raise ValueError(f'Worktree {dest} is locked, ' + (
                    'its Pod job is open.' if lock == 'Pod job open' else f'reason: {"none given" if lock is True else lock}.')) from None
        echo(done(cmd))
        return 0
    # The contract engine still checks the topology before a Git effect.
    execute_checked(cmd)
    try:
        created(project, dest, parent=parent, name=display, no_parent=no_parent)
    except (ValueError, KeyError, TypeError, OSError, subprocess.TimeoutExpired) as error:
        echo('Worktree created; Orca metadata needs attention: ' + str(error))
        if 'orca worktree show' not in str(error):
            echo(f'  Inspect: orca worktree show --environment local --worktree path:{dest} --json')
        return CREATED_METADATA_PENDING
    echo(done(cmd))
    return 0
