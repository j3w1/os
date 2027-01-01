"""Hourly and manual cleanup of surely finished task tabs, folders and branches (#438)."""
from __future__ import annotations

import argparse, contextlib, dataclasses, fcntl, hashlib, json, os, pathlib, re, stat, subprocess, sys, time
from typing import Any, Callable

import om_core as c
import om_pod_reads as pod_reads
import om_settings as settings_mod
import om_worktree as wt

HOURLY_MAX_FOLDERS, HOURLY_MAX_BRANCHES, HOURLY_BUDGET_SECONDS = 5, 10, 120.0
OID_RE = re.compile(r'[0-9a-f]{40}(?:[0-9a-f]{24})?\Z')
GITHUB_REMOTE_RE = re.compile(
    r'(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?\Z'
)
WAIT_ON_RE = re.compile(r'(?im)^\s*(?:[-*•]\s*)?(?:\*\*)?waits?\s+on(?:\*\*)?\s*:\s*(.+)$')
CACHE_DIRS = frozenset({
    '__pycache__', '.pytest_cache', '.mypy_cache', '.ruff_cache', '.hypothesis', '.tox', '.nox',
    'node_modules', '.next', '.nuxt', '.turbo', '.parcel-cache', '.vite', '.svelte-kit', '.astro',
    'test-results', 'playwright-report', 'htmlcov',
})
CACHE_EXACT_FILES = frozenset({'.orca/drops/.gitignore', '.claude/scheduled_tasks.lock', '.coverage'})
_EXACT_PARENTS = frozenset(
    str(p) for rel in CACHE_EXACT_FILES for p in pathlib.PurePosixPath(rel).parents if str(p) != '.'
)


class ReadError(ValueError):
    """Any failed or incomplete read of Git, GitHub, Pod, Orca or /proc."""


class CleanupBusy(ValueError):
    """Another cleanup run already holds the lock."""


def cleanup_enabled(path: pathlib.Path | str | None = None) -> bool:
    """Read [cleanup].enabled fresh from settings; fail closed on invalid settings."""
    target = settings_mod.SETTINGS_PATH if path is None else pathlib.Path(path)
    data = settings_mod.load(target, allow_missing=(path is None and not settings_mod._is_installed()),
                             owner_uid=0 if path is None else None, check_mode=(path is None))
    return bool(data['cleanup']['enabled'])


def _run_owner(argv: list[str], *, timeout: int = 30, env: dict[str, str] | None = None) -> tuple[int, str, str]:
    cmd = c.as_owner(argv) if os.geteuid() == 0 else list(argv)
    try:
        p = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           text=True, timeout=timeout, env=env if os.geteuid() != 0 else None)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ReadError(f'Command {argv[0]} failed: {exc}') from None
    return p.returncode, p.stdout, p.stderr


def _parse_json(raw: str, what: str) -> Any:
    try:
        return pod_reads.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise ReadError(f'{what} returned invalid JSON: {exc}') from None


def _state_read(*args: str) -> dict[str, Any]:
    if os.geteuid() == 0:
        import om_cleanup_state as cs
        fn = {'role-reservations': lambda: cs.role_snapshot(args[1]),
              'terminal-cwds': cs.terminal_cwds, 'folder-procs': lambda: cs.folder_procs(args[1])}[args[0]]
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            raise ReadError(f'State read {args[0]} failed: {exc}') from None
    rc, raw = c.capture(['sudo', '-n', '/usr/bin/python3', '-I', str(c.INSTALLED / 'lib/om_cleanup_state.py'), *args])
    if rc != 0 or not isinstance(data := _parse_json(raw, args[0]), dict):
        raise ReadError(f'State read {args[0]} failed (exit {rc}).')
    return data


def _default_roles(repo: str) -> dict[str, Any]:
    snap = _state_read('role-reservations', repo)
    if (not isinstance(snap.get('roles'), dict) or not isinstance(snap.get('branches'), dict)
            or any(not isinstance(k, str) or not isinstance(v, str)
                   for d in (snap['roles'], snap['branches']) for k, v in d.items())):
        raise ReadError('Role reservations returned malformed data.')
    return snap


def _default_cwds() -> dict[str, list[dict]]:
    if os.geteuid() == 0:
        return _state_read('terminal-cwds')['terminals']
    try:
        return wt._run_orca_terminal_cwds()
    except ValueError as exc:
        raise ReadError(str(exc)) from None


def _default_folder_procs(dest: pathlib.Path) -> list[int]:
    pids = _state_read('folder-procs', str(dest)).get('pids')
    if not isinstance(pids, list) or any(type(p) is not int or p <= 0 for p in pids):
        raise ReadError('Folder processes returned malformed data.')
    return pids


@dataclasses.dataclass
class Runner:
    run_owner: Callable[..., tuple[int, str, str]] = _run_owner
    read_roles: Callable[[str], dict[str, Any]] = _default_roles
    read_terminal_cwds: Callable[[], dict[str, list[dict]]] = _default_cwds
    read_folder_procs: Callable[[pathlib.Path], list[int]] = _default_folder_procs
    read_pod: Callable[[dict[str, str] | None], tuple[int, str]] | None = None
    read_orca_terminals: Callable[[], dict[str, Any]] | None = None
    read_orca_agents: Callable[[], dict[str, Any]] | None = None
    close_orca_tab: Callable[[str], None] | None = None
    remove_worktree: Callable[[pathlib.Path, pathlib.Path], None] | None = None
    gh_api: Callable[..., Any] | None = None
    assert_not_role: Callable[[str, pathlib.Path], None] | None = None
    clock: Callable[[], float] = time.monotonic

    def _orca(self, *words: str) -> dict[str, Any]:
        from om_orca_names import local_orca_env
        rc, out, err = self.run_owner(['orca-ide', *words, '--json'], timeout=30, env=local_orca_env())
        if rc != 0:
            raise ReadError(f'Orca {words[0]} {words[1]} failed (exit {rc}): {(err or out).strip()[:120]}')
        reply = _parse_json(out, f'Orca {words[0]} {words[1]}')
        if not isinstance(reply, dict) or reply.get('ok') is not True:
            raise ReadError(f'Orca {words[0]} {words[1]} was not accepted.')
        return reply

    def pod_all(self, env: dict[str, str] | None = None) -> tuple[int, str]:
        if self.read_pod is not None:
            return self.read_pod(env)
        rc, out, _ = self.run_owner([c.pod_bin(), 'status', '--all', '--json'], timeout=30,
                                    env=wt._canonical_pod_env() if env is None else env)
        return rc, out

    def orca_terminals(self) -> dict[str, Any]:
        if self.read_orca_terminals is not None:
            return self.read_orca_terminals()
        from om_orca_names import ORCA_SNAPSHOT_LIMIT
        res = self._orca('terminal', 'list', '--environment', 'local', '--limit', str(ORCA_SNAPSHOT_LIMIT)).get('result')
        if not isinstance(res, dict):
            raise ReadError('Orca terminal list result missing.')
        return res

    def orca_agents(self) -> dict[str, Any]:
        if self.read_orca_agents is not None:
            return self.read_orca_agents()
        res = self._orca('agent', 'list', '--environment', 'local').get('result')
        if not isinstance(res, dict):
            raise ReadError('Orca agent list result missing.')
        return res

    def close_tab(self, handle: str) -> None:
        if self.close_orca_tab is not None:
            self.close_orca_tab(handle)
        else:
            self._orca('terminal', 'close', '--environment', 'local', '--terminal', handle, '--tab')

    def git(self, repo_dir: pathlib.Path, *args: str, timeout: int = 30) -> tuple[int, str, str]:
        return self.run_owner(['git', '-C', str(repo_dir), *args], timeout=timeout)

    def remove_wt(self, root: pathlib.Path, dest: pathlib.Path) -> None:
        if self.remove_worktree is not None:
            self.remove_worktree(root, dest)
        elif os.geteuid() == 0:
            rc, out, err = self.run_owner(
                ['/usr/bin/python3', '-I', str(c.INSTALLED / 'lib/om_task_cleanup.py'), '--remove-worktree', str(root), str(dest)],
                timeout=60,
            )
            if rc != 0:
                raise ValueError((err or out).strip() or f'worktree remove failed (exit {rc})')
        else:
            _remove_worktree_locked(root, dest)

    def github(self, endpoint: str, *, paginate: bool = False) -> Any:
        if self.gh_api is not None:
            return self.gh_api(endpoint, paginate=paginate)
        rc, out, err = self.run_owner(['gh', 'api', *(['--paginate', '--slurp'] if paginate else []), endpoint], timeout=30)
        if rc != 0:
            raise ReadError(f'GitHub API {endpoint} failed (exit {rc}): {(err or out).strip()[:120]}')
        data = _parse_json(out, f'GitHub API {endpoint}')
        if not paginate:
            return data
        if not isinstance(data, list) or any(not isinstance(page, list) for page in data):
            raise ReadError(f'GitHub API {endpoint} returned malformed paginated data.')
        return [item for page in data for item in page]


def _remove_worktree_locked(root: pathlib.Path, dest: pathlib.Path) -> None:
    with wt._pod_checkout_locks(dest):
        rc, out, err = _run_owner(['git', '-C', str(root), 'worktree', 'remove', '--', str(dest)], timeout=60)
        if rc != 0:
            raise ValueError((err or out).strip() or f'git worktree remove failed (exit {rc})')


@contextlib.contextmanager
def cleanup_lock(lock_path: pathlib.Path | None = None):
    target = (c.HOME / '.local/state/om/task-cleanup.lock') if lock_path is None else pathlib.Path(lock_path)
    if target.parent.parent.is_symlink() or target.parent.is_symlink():
        raise ReadError(f'Cleanup lock directory is a symlink: {target.parent}')
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.parent.is_symlink():
        raise ReadError(f'Cleanup lock directory is a symlink: {target.parent}')
    try:
        fd = os.open(target, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError as exc:
        raise ReadError(f'Cannot open cleanup lock {target}: {exc}') from None
    try:
        info, allowed = os.fstat(fd), {0, os.geteuid()}
        with contextlib.suppress(KeyError):
            allowed.add(c.uidgid()[0])
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid not in allowed:
            raise ReadError(f'Unsafe cleanup lock file: {target}')
        if os.geteuid() == 0 and info.st_uid == 0:
            with contextlib.suppress(KeyError, OSError):
                os.fchown(fd, *c.uidgid())
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CleanupBusy('Another finished-job cleanup run is already active.') from None
        yield
    finally:
        os.close(fd)


def _is_cache(rel: str) -> bool:
    parts = pathlib.PurePosixPath(rel).parts
    return (rel in CACHE_EXACT_FILES or parts[-1].endswith(('.pyc', '.pyo'))
            or any(p in CACHE_DIRS or p.endswith('.egg-info') for p in parts))


def _first_non_cache(dest: pathlib.Path, relpath: str) -> str | None:
    rel = relpath.rstrip('/')
    if not rel or _is_cache(rel):
        return None if rel else relpath
    full = dest / rel
    try:
        info = full.lstat()
    except OSError:
        return rel
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or rel not in _EXACT_PARENTS:
        return rel
    count, stack = 0, [full]
    while stack:
        cur = stack.pop()
        try:
            children = sorted(cur.iterdir(), key=lambda p: p.name)
        except OSError:
            return cur.relative_to(dest).as_posix()
        for child in children:
            count += 1
            crel = child.relative_to(dest).as_posix()
            try:
                cinfo = child.lstat()
            except OSError:
                return crel
            if count > 10_000 or stat.S_ISLNK(cinfo.st_mode):
                return crel
            if stat.S_ISDIR(cinfo.st_mode):
                if child.name in CACHE_DIRS or child.name.endswith('.egg-info'):
                    continue
                if crel in _EXACT_PARENTS:
                    stack.append(child)
                    continue
                return crel
            if not _is_cache(crel):
                return crel
    return None


def check_cleanliness(dest: pathlib.Path, runner: Runner) -> str | None:
    rc, out, err = runner.git(dest, 'status', '--porcelain=v1', '-z', '--untracked-files=all', '--ignored=matching')
    if rc != 0:
        raise ReadError(f'git status failed in {dest}: {(err or out).strip()[:120]}')
    tokens, i, first_ign = out.split('\0'), 0, None
    while i < len(tokens):
        entry = tokens[i]
        i += 1
        if not entry:
            continue
        if len(entry) < 4:
            raise ReadError(f'Malformed git status entry in {dest}.')
        code, rel = entry[:2], entry[3:]
        if 'R' in code or 'C' in code:
            i += 1
        if code != '!!':
            return f'dirty: {rel}'
        if first_ign is None and (bad := _first_non_cache(dest, rel)) is not None:
            first_ign = bad
    return f'ignored non-cache file: {first_ign}' if first_ign is not None else None


def check_git_locks(root: pathlib.Path, dest: pathlib.Path | None, wt_row: dict | None, branch: str | None) -> str | None:
    if wt_row and wt_row.get('locked'):
        r = wt_row['locked']
        return f'Git worktree locked ({r if isinstance(r, str) else "locked"})'
    if dest is not None:
        dot_git = dest / '.git'
        try:
            info = dot_git.lstat()
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise ReadError(f'Worktree .git is not a regular file: {dot_git}')
            text = dot_git.read_text(encoding='utf-8').strip()
            if not text.startswith('gitdir: '):
                raise ReadError(f'Malformed worktree .git pointer in {dest}.')
            gd = pathlib.Path(text[8:].strip())
            gd = gd if gd.is_absolute() else (dest / gd).resolve()
            names = sorted(p.name for p in gd.iterdir())
        except OSError as exc:
            raise ReadError(f'Cannot inspect Git metadata for {dest}: {exc}') from None
        for name in names:
            if name == 'locked' or name.endswith('.lock'):
                return f'Git lock present ({name})'
    for rel in ('packed-refs.lock', 'shallow.lock'):
        if (root / '.git' / rel).exists():
            return f'Git lock present ({rel})'
    if branch and (root / '.git/refs/heads' / (branch + '.lock')).exists():
        return f'Git branch lock present ({branch}.lock)'
    return None


def _excluded_worktree(repo: str, root: pathlib.Path, dest: pathlib.Path, branch: str | None, roles: dict) -> bool:
    import om_coordinator_launch as launch
    return (dest == root or dest.parent != c.HOME / 'worktrees' / repo or dest.name in ('lead', 'director', 'analysts')
            or launch._is_analysts_root_path(dest) or launch._is_under_analysts_root(dest) or str(dest) in roles['roles']
            or launch.reserved_role_worktree_reason(dest, branch=branch, worktrees_root=c.HOME / 'worktrees') is not None)


def _excluded_branch(branch: str, target_branch: str, roles: dict) -> bool:
    import om_coordinator_launch as launch
    return branch == target_branch or branch.startswith('os/') or branch in roles['branches'] or launch.is_reserved_role_branch(branch)


def _read_pod(runner: Runner) -> list[pod_reads.Row]:
    try:
        rows = pod_reads.objectives(*runner.pod_all(wt._canonical_pod_env()))
    except (pod_reads.Problem, ValueError, TypeError) as exc:
        raise ReadError(f'Pod status unreadable: {exc}') from None
    for row in rows:
        if row.problem is not None:
            raise ReadError(f'Pod objective {row.objective} ({row.repository}) unreadable: {row.problem}')
    return rows


def _pod_blocks(pod_rows: list[pod_reads.Row], repo_slug: str, dest: pathlib.Path | None,
                branch: str | None, pr_num: int | None = None) -> str | None:
    for r in pod_rows:
        if dest is not None and r.worktree and wt._path_matches(r.worktree, dest):
            return f'open Pod objective {r.objective}'
        if r.repository == repo_slug and branch and r.branch == branch:
            return f'open Pod objective {r.objective} on branch {branch}'
        if r.repository == repo_slug and pr_num is not None and r.pr == pr_num:
            return f'open Pod objective {r.objective} on PR #{pr_num}'
    return None


def _check_in_use(dest: pathlib.Path, runner: Runner, *, allow_ended_tabs: bool) -> tuple[list[str], str | None]:
    from om_admin_fam_pod import complete_local_scope, is_processless_disconnected_terminal
    terms, cwd_map = runner.orca_terminals(), runner.read_terminal_cwds()
    rows = terms.get('terminals') if isinstance(terms, dict) else None
    if (not isinstance(rows, list) or terms.get('truncated') is not False or terms.get('nextCursor') is not None
            or type(terms.get('totalCount')) is not int or terms['totalCount'] != len(rows)
            or not complete_local_scope(terms.get('hostScope') or {})):
        raise ReadError('Orca terminal list is incomplete or truncated.')
    local, by_tab = [], {}
    for row in rows:
        if not isinstance(row, dict):
            raise ReadError('Orca terminal list contains a malformed row.')
        if row.get('executionHostId') not in (None, 'local'):
            continue
        if not isinstance(row.get('handle'), str) or not row['handle'] or type(row.get('connected')) is not bool:
            raise ReadError('Orca terminal list contains a malformed local terminal row.')
        local.append(row)
        if isinstance(row.get('tabId'), str) and row['tabId']:
            by_tab.setdefault(row['tabId'], []).append(row)
    matches = lambda r: any(isinstance(r.get(k), str) and wt._path_matches(r[k], dest) for k in ('worktreePath', 'cwd'))
    def ended(r: dict) -> bool:
        if is_processless_disconnected_terminal(r):
            return True
        if r.get('verdict') != 'exited':
            return False
        pane = f"{r['tabId']}:{r['leafId']}" if (r.get('tabId') and r.get('leafId')) else None
        return not [p for p in cwd_map.get(r['handle'], ()) if pane is None or p.get('pane') == pane]
    ended_tabs = []
    for row in local:
        if not matches(row):
            continue
        if not ended(row):
            return [], f"live Orca terminal {row['handle']}"
        if isinstance(row.get('tabId'), str) and any(not matches(s) or not ended(s) for s in by_tab.get(row['tabId'], ())):
            return [], f"shared Orca tab {row['tabId']} has another live or foreign pane"
        ended_tabs.append(row['handle'])
    skip = set(ended_tabs) if allow_ended_tabs else set()
    kept_rows = [r for r in rows if r.get('handle') not in skip]
    view = dict(terms, terminals=kept_rows, totalCount=len(kept_rows))
    try:
        wt.assert_not_in_use(dest, pod_runner=runner.pod_all, orca_runner=lambda: view,
                             cwd_runner=lambda: cwd_map, agent_runner=runner.orca_agents)
    except ValueError as exc:
        msg = str(exc)
        if ' is still in use by ' in msg:
            return [], msg.split(' is still in use by ', 1)[1].split('. ', 1)[0]
        raise ReadError(msg) from None
    pids = runner.read_folder_procs(dest)
    return ([], f'live process in folder (pid {pids[0]})') if pids else (ended_tabs, None)


def _repo_snapshot(repo: str, root: pathlib.Path, runner: Runner, *, fetch: bool) -> dict[str, Any]:
    roles = runner.read_roles(repo)
    rc1, url, err1 = runner.git(root, 'config', '--get', 'remote.origin.url')
    m = GITHUB_REMOTE_RE.fullmatch(url.strip().splitlines()[-1] if url.strip() else '') if rc1 == 0 else None
    if not m:
        raise ReadError(f'Origin of {root} is unreadable or not GitHub: {err1.strip()[:120]}')
    slug = m.group(1)
    rc2, ref, err2 = runner.git(root, 'symbolic-ref', 'refs/remotes/origin/HEAD')
    ref = ref.strip()
    if rc2 != 0 or not ref.startswith('refs/remotes/origin/'):
        raise ReadError(f'Cannot read origin/HEAD for {root}: {err2.strip()[:120]}')
    target = ref.removeprefix('refs/remotes/origin/')
    if fetch:
        rc_f, _, err_f = runner.git(root, 'fetch', '--quiet', '--no-tags', 'origin',
                                    f'refs/heads/{target}:refs/remotes/origin/{target}', timeout=45)
        if rc_f != 0:
            raise ReadError(f'git fetch origin {target} failed: {err_f.strip()[:120]}')
    rc3, ls_out, err3 = runner.git(root, 'ls-remote', 'origin', 'refs/heads/*', 'refs/pull/*/head', timeout=45)
    if rc3 != 0:
        raise ReadError(f'git ls-remote failed: {(err3 or ls_out).strip()[:120]}')
    remote_heads, pr_by_sha = {}, {}
    for line in ls_out.splitlines():
        if not line.strip():
            continue
        oid, sep, rname = line.partition('\t')
        if not sep or not OID_RE.fullmatch(oid):
            raise ReadError('Malformed git ls-remote output.')
        if rname.startswith('refs/heads/'):
            remote_heads[rname.removeprefix('refs/heads/')] = oid
        elif rname.startswith('refs/pull/') and rname.endswith('/head') and rname[10:-5].isdigit():
            pr_by_sha.setdefault(oid, []).append(int(rname[10:-5]))
    pr_rows = runner.github(f'repos/{slug}/pulls?state=open&per_page=100', paginate=True)
    if not isinstance(pr_rows, list):
        raise ReadError('Open PR list is malformed.')
    open_heads, open_bases = {}, {}
    for pr in pr_rows:
        if (not isinstance(pr, dict) or type(pr.get('number')) is not int or pr.get('state') != 'open'
                or not isinstance(pr.get('head'), dict) or not isinstance(pr.get('base'), dict)
                or not isinstance(pr['head'].get('ref'), str) or not isinstance(pr['base'].get('ref'), str)):
            raise ReadError('Open PR entry is malformed.')
        open_heads[pr['head']['ref']] = pr['number']
        open_bases[pr['base']['ref']] = pr['number']
    rc4, porc, err4 = runner.git(root, 'worktree', 'list', '--porcelain')
    if rc4 != 0:
        raise ReadError(f'git worktree list failed: {(err4 or porc).strip()[:120]}')
    wt_rows, by_branch = wt.entries(porc), {}
    for row in wt_rows:
        if (br := str(row.get('branch', '')).removeprefix('refs/heads/')) and row.get('worktree'):
            by_branch.setdefault(br, []).append(str(row['worktree']))
    rc5, refs, err5 = runner.git(root, 'for-each-ref', '--format=%(objectname)\t%(refname:short)', 'refs/heads')
    if rc5 != 0:
        raise ReadError(f'git for-each-ref failed: {(err5 or refs).strip()[:120]}')
    local_branches = {}
    for line in refs.splitlines():
        if not line.strip():
            continue
        oid, sep, name = line.partition('\t')
        if not sep or not OID_RE.fullmatch(oid) or not name:
            raise ReadError('Malformed git for-each-ref output.')
        local_branches[name] = oid
    return {
        'roles': roles, 'slug': slug, 'target': target, 'remote_heads': remote_heads, 'pr_by_sha': pr_by_sha,
        'open_heads': open_heads, 'open_bases': open_bases, 'pod_rows': _read_pod(runner),
        'wt_rows': wt_rows, 'by_branch': by_branch, 'local_branches': local_branches, 'cache': {},
    }


def _issue_wait_blocker(slug: str, branch: str | None, pr_num: int | None, runner: Runner, cache: dict) -> str | None:
    def matches(text: str) -> bool:
        for m in WAIT_ON_RE.finditer(text or ''):
            line = m.group(1)
            if branch and re.search(rf'(?<![A-Za-z0-9._/-]){re.escape(branch)}(?![A-Za-z0-9._/-])', line):
                return True
            if pr_num is not None and re.search(rf'(?<!\w)#{pr_num}\b', line):
                return True
        return False
    if 'issues' not in cache:
        raw = runner.github(f'repos/{slug}/issues?state=open&per_page=100', paginate=True)
        if not isinstance(raw, list):
            raise ReadError('Open issue list is malformed.')
        cache['issues'] = [i for i in raw if isinstance(i, dict) and 'pull_request' not in i]
    for issue in cache['issues']:
        num = issue.get('number')
        if type(num) is not int:
            raise ReadError('Open issue entry is malformed.')
        body = issue.get('body') or ''
        if matches(body):
            return f'open issue #{num} wait names this branch'
        labels = [lb.get('name', '') for lb in (issue.get('labels') or ()) if isinstance(lb, dict)]
        if any(n.startswith('wait:') for n in labels) or 'waits on' in body.lower():
            if num not in cache.setdefault('comments', {}):
                cms = runner.github(f'repos/{slug}/issues/{num}/comments?per_page=100', paginate=True)
                if not isinstance(cms, list) or any(not isinstance(cm, dict) for cm in cms):
                    raise ReadError(f'Comments for issue #{num} are malformed.')
                cache['comments'][num] = cms
            if any(matches(cm.get('body') or '') for cm in cache['comments'][num]):
                return f'open issue #{num} wait names this branch'
    return None


def _prove_safe(root: pathlib.Path, snap: dict, branch: str | None, tip_sha: str, runner: Runner,
                *, remote_only: bool = False) -> tuple[str | None, str | None]:
    if not OID_RE.fullmatch(tip_sha):
        raise ReadError(f'Invalid commit OID: {tip_sha!r}')
    if branch and branch in snap['open_heads']:
        return None, f"open PR #{snap['open_heads'][branch]} uses branch as head"
    if branch and branch in snap['open_bases']:
        return None, f"open PR #{snap['open_bases'][branch]} uses branch as base"
    target_ref = f"refs/remotes/origin/{snap['target']}"
    has_local = (runner.git(root, 'cat-file', '-e', f'{tip_sha}^{{commit}}')[0] == 0) if remote_only else True
    if has_local:
        rc, _, err = runner.git(root, 'merge-base', '--is-ancestor', tip_sha, target_ref)
        if rc == 0:
            return 'direct', None
        if rc != 1:
            raise ReadError(f'git merge-base failed: {err.strip()[:120]}')
        rc_t, ttree, err_t = runner.git(root, 'rev-parse', '--verify', f'{target_ref}^{{tree}}')
        if rc_t != 0 or not OID_RE.fullmatch(ttree.strip()):
            raise ReadError(f'Cannot resolve target tree {target_ref}: {err_t.strip()[:120]}')
        rc_m, mt, err_m = runner.git(root, 'merge-tree', '--write-tree', target_ref, tip_sha)
        if rc_m == 0 and mt.splitlines() and mt.splitlines()[0].strip() == ttree.strip():
            return 'squashed-tree', None
        if rc_m not in (0, 1):
            raise ReadError(f'git merge-tree failed: {err_m.strip()[:120]}')
    closed_reason, pr_cache = None, snap['cache'].setdefault('prs', {})
    for pr_num in sorted(snap['pr_by_sha'].get(tip_sha, ())):
        if pr_num not in pr_cache:
            pr = runner.github(f"repos/{snap['slug']}/pulls/{pr_num}", paginate=False)
            if (not isinstance(pr, dict) or pr.get('number') != pr_num or pr.get('state') not in ('open', 'closed')
                    or not isinstance(pr.get('head'), dict) or not isinstance(pr['head'].get('sha'), str)):
                raise ReadError(f'Pull request #{pr_num} response is malformed.')
            pr_cache[pr_num] = pr
        pr = pr_cache[pr_num]
        if pr['head']['sha'] != tip_sha:
            continue
        if pr['state'] == 'open':
            return None, f'open PR #{pr_num} uses commit'
        if isinstance(pr.get('merged_at'), str) and pr['merged_at']:
            return f'merged-pr#{pr_num}', None
        if block := (_pod_blocks(snap['pod_rows'], snap['slug'], None, branch, pr_num=pr_num)
                     or _issue_wait_blocker(snap['slug'], branch, pr_num, runner, snap['cache'])):
            closed_reason = block
            continue
        return f'closed-pr#{pr_num}', None
    return None, (closed_reason or f"unmerged commit {tip_sha[:12]} not on {snap['target']} or closed PR")


def _check_worktree(repo: str, root: pathlib.Path, dest: pathlib.Path, branch: str | None, expected_sha: str,
                    runner: Runner, *, snap: dict | None, allow_ended_tabs: bool) -> tuple[str | None, list[str], str | None]:
    s = _repo_snapshot(repo, root, runner, fetch=False) if snap is None else snap
    if _excluded_worktree(repo, root, dest, branch, s['roles']):
        return None, [], 'excluded role or Analysts folder'
    if os.geteuid() != 0 and runner.assert_not_role is not None:
        try:
            runner.assert_not_role(repo, dest)
        except ValueError as exc:
            if str(exc).startswith('kept: '):
                return None, [], str(exc)
            raise ReadError(str(exc)) from None
    if dest.is_symlink() or not dest.exists():
        return None, [], 'worktree missing or symlink'
    wt_row = next((r for r in s['wt_rows'] if r.get('worktree') == str(dest)), None)
    if wt_row is None:
        return None, [], 'worktree no longer registered'
    if (cur_sha := str(wt_row.get('HEAD', ''))) != expected_sha:
        return None, [], f'new commit appeared ({cur_sha[:12]} != {expected_sha[:12]})'
    if (cur_br := str(wt_row.get('branch', '')).removeprefix('refs/heads/') or None) != branch:
        return None, [], f'branch changed ({cur_br or "detached"})'
    if reason := (check_git_locks(root, dest, wt_row, branch) or check_cleanliness(dest, runner)
                  or _pod_blocks(s['pod_rows'], s['slug'], dest, branch)):
        return None, [], reason
    ended_tabs, holder = _check_in_use(dest, runner, allow_ended_tabs=allow_ended_tabs)
    if holder:
        return None, [], holder
    proof, safe_reason = _prove_safe(root, s, branch, expected_sha, runner)
    return proof, ended_tabs, safe_reason


def _check_branch(repo: str, root: pathlib.Path, branch: str, expected_sha: str, runner: Runner,
                  *, snap: dict | None, remote: bool) -> tuple[str | None, str | None]:
    s = _repo_snapshot(repo, root, runner, fetch=False) if snap is None else snap
    if _excluded_branch(branch, s['target'], s['roles']):
        return None, 'excluded role or target branch'
    wt.explicit_branch(root, branch)
    if not remote:
        if s['by_branch'].get(branch):
            return None, 'branch is checked out in another folder'
        if lock_reason := check_git_locks(root, None, None, branch):
            return None, lock_reason
        if (cur := s['local_branches'].get(branch)) != expected_sha:
            return None, f'branch moved ({(cur or "absent")[:12]} != {expected_sha[:12]})'
    else:
        if (cur_rem := s['remote_heads'].get(branch)) is None:
            return None, None
        if cur_rem != expected_sha:
            return None, f'remote commit differs ({cur_rem[:12]} != {expected_sha[:12]})'
    if pod_reason := _pod_blocks(s['pod_rows'], s['slug'], None, branch):
        return None, pod_reason
    return _prove_safe(root, s, branch, expected_sha, runner, remote_only=remote)


def _delete_remote(repo: str, root: pathlib.Path, branch: str, tip_sha: str, runner: Runner, report: dict) -> bool:
    p4, r4 = _check_branch(repo, root, branch, tip_sha, runner, snap=None, remote=True)
    if r4:
        report['kept'].append({'item': f'remote-branch:{branch}', 'reason': r4})
        return False
    if not p4:
        return False
    rc, out, err = runner.git(root, 'push', 'origin', f'--force-with-lease=refs/heads/{branch}:{tip_sha}',
                              '--', f':refs/heads/{branch}', timeout=45)
    if rc != 0:
        raise ValueError(f'git push delete failed for {branch}: {(err or out).strip()[:120]}')
    report['removed'].append({'kind': 'github-branch', 'name': branch, 'commit': tip_sha, 'proof': p4})
    report['logs'].append(f'removed github-branch {repo} {branch} commit={tip_sha[:12]} ({tip_sha}) [{p4}]')
    return True


def _delete_branch_pair(repo: str, root: pathlib.Path, branch: str, tip_sha: str, runner: Runner, report: dict) -> bool:
    p3, r3 = _check_branch(repo, root, branch, tip_sha, runner, snap=None, remote=False)
    if r3 or not p3:
        report['kept'].append({'item': f'branch:{branch}', 'reason': r3 or 'branch changed before delete'})
        return False
    rc, out, err = runner.git(root, 'update-ref', '-d', f'refs/heads/{branch}', tip_sha)
    if rc != 0:
        raise ValueError(f'git update-ref -d failed for {branch}: {(err or out).strip()[:120]}')
    report['removed'].append({'kind': 'local-branch', 'name': branch, 'commit': tip_sha, 'proof': p3})
    report['logs'].append(f'removed local-branch {repo} {branch} commit={tip_sha[:12]} ({tip_sha}) [{p3}]')
    _delete_remote(repo, root, branch, tip_sha, runner, report)
    return True


def _process_repo(repo: str, *, apply: bool, runner: Runner, max_folders: int | None,
                  max_branches: int | None, deadline: float | None) -> dict[str, Any]:
    repo = wt.registered(repo)
    root, _ = wt.roots(repo)
    report: dict[str, Any] = {'project': repo, 'would_remove': [], 'removed': [], 'kept': [], 'logs': [], 'errors': []}
    if not root.is_dir():
        return report
    over_budget = lambda: deadline is not None and runner.clock() >= deadline

    # Phase 1: complete read-only look across the repository; any ReadError aborts with zero removals.
    wt_ready: list[tuple[pathlib.Path, str | None, str, str, list[str]]] = []
    br_ready: list[tuple[str, str, str, bool]] = []
    try:
        snap = _repo_snapshot(repo, root, runner, fetch=True)
        handled_branches: set[str] = set()
        for row in snap['wt_rows']:
            if not isinstance(row.get('worktree'), str) or not row['worktree']:
                continue
            dest = pathlib.Path(row['worktree'])
            branch = str(row.get('branch', '')).removeprefix('refs/heads/') or None
            if _excluded_worktree(repo, root, dest, branch, snap['roles']):
                continue
            if branch:
                handled_branches.add(branch)
            tip_sha = str(row.get('HEAD', ''))
            if not OID_RE.fullmatch(tip_sha):
                raise ReadError(f'Worktree {dest.name} has unreadable HEAD.')
            proof, ended_tabs, reason = _check_worktree(repo, root, dest, branch, tip_sha, runner, snap=snap, allow_ended_tabs=True)
            if reason or not proof:
                report['kept'].append({'item': f'worktree:{dest.name}', 'reason': reason or 'unproved commit'})
            else:
                wt_ready.append((dest, branch, tip_sha, proof, ended_tabs))
        for is_rem, src in ((False, snap['local_branches']), (True, snap['remote_heads'])):
            kind = 'remote-branch' if is_rem else 'branch'
            for branch, tip_sha in sorted(src.items()):
                if (branch in handled_branches or _excluded_branch(branch, snap['target'], snap['roles'])
                        or (not is_rem and snap['by_branch'].get(branch)) or (is_rem and branch in snap['local_branches'])):
                    continue
                proof, reason = _check_branch(repo, root, branch, tip_sha, runner, snap=snap, remote=is_rem)
                if reason or not proof:
                    report['kept'].append({'item': f'{kind}:{branch}', 'reason': reason or 'unproved commit'})
                else:
                    br_ready.append((branch, tip_sha, proof, is_rem))
    except (ReadError, ValueError) as exc:
        report['kept'].clear()
        report['errors'].append(str(exc))
        return report

    if not apply:
        for dest, branch, tip_sha, proof, ended_tabs in wt_ready:
            for h in ended_tabs:
                report['would_remove'].append({'kind': 'tab', 'name': h, 'worktree': dest.name, 'commit': tip_sha, 'proof': proof})
            report['would_remove'].append({'kind': 'folder', 'name': dest.name, 'commit': tip_sha, 'proof': proof})
            if branch and not _excluded_branch(branch, snap['target'], snap['roles']) and len(snap['by_branch'].get(branch, ())) <= 1:
                report['would_remove'].append({'kind': 'local-branch', 'name': branch, 'commit': tip_sha, 'proof': proof})
                if snap['remote_heads'].get(branch) == tip_sha:
                    report['would_remove'].append({'kind': 'github-branch', 'name': branch, 'commit': tip_sha, 'proof': proof})
        for branch, tip_sha, proof, is_rem in br_ready:
            if not is_rem:
                report['would_remove'].append({'kind': 'local-branch', 'name': branch, 'commit': tip_sha, 'proof': proof})
            if is_rem or snap['remote_heads'].get(branch) == tip_sha:
                report['would_remove'].append({'kind': 'github-branch', 'name': branch, 'commit': tip_sha, 'proof': proof})
        return report

    # Phase 2: apply in strict order (tab -> folder -> local branch -> GitHub branch), rechecking right before each step.
    folders_done, branches_done = 0, 0
    for dest, branch, tip_sha, _, ended_tabs in wt_ready:
        if over_budget() or (max_folders is not None and folders_done >= max_folders):
            break
        item = f'worktree:{dest.name}'
        try:
            aborted = False
            for handle in ended_tabs:
                p2, tabs2, r2 = _check_worktree(repo, root, dest, branch, tip_sha, runner, snap=None, allow_ended_tabs=True)
                if r2 or not p2 or handle not in tabs2:
                    report['kept'].append({'item': item, 'reason': r2 or 'tab state changed before close'})
                    aborted = True
                    break
                runner.close_tab(handle)
                report['removed'].append({'kind': 'tab', 'name': handle, 'commit': tip_sha, 'proof': p2})
                report['logs'].append(f'removed tab {repo} {dest.name} {handle} commit={tip_sha[:12]} ({tip_sha}) [{p2}]')
            if aborted:
                continue
            p2, _, r2 = _check_worktree(repo, root, dest, branch, tip_sha, runner, snap=None, allow_ended_tabs=False)
            if r2 or not p2:
                report['kept'].append({'item': item, 'reason': r2 or 'folder state changed before removal'})
                continue
            runner.remove_wt(root, dest)
            folders_done += 1
            report['removed'].append({'kind': 'folder', 'name': dest.name, 'commit': tip_sha, 'proof': p2})
            report['logs'].append(f'removed folder {repo} {dest.name} commit={tip_sha[:12]} ({tip_sha}) [{p2}]')
            if branch and not _excluded_branch(branch, snap['target'], snap['roles']):
                _delete_branch_pair(repo, root, branch, tip_sha, runner, report)
        except (ReadError, ValueError) as exc:
            report['errors'].append(f'{item}: {exc}')
            return report

    for branch, tip_sha, _, is_rem in br_ready:
        if over_budget() or (max_branches is not None and branches_done >= max_branches):
            break
        try:
            if (_delete_remote if is_rem else _delete_branch_pair)(repo, root, branch, tip_sha, runner, report):
                branches_done += 1
        except (ReadError, ValueError) as exc:
            report['errors'].append(f'branch:{branch}: {exc}')
            return report
    return report


def run_cleanup(*, projects: list[str] | None = None, apply: bool = False, runner: Runner | None = None,
                max_folders: int | None = None, max_branches: int | None = None,
                budget_seconds: float | None = None, lock_path: pathlib.Path | None = None) -> dict[str, Any]:
    active = Runner() if runner is None else runner
    if active.assert_not_role is None and os.geteuid() != 0:
        active = dataclasses.replace(active, assert_not_role=wt.assert_not_role)
    repo_list = list(c.config()['repos']) if projects is None else list(projects)
    deadline = (active.clock() + budget_seconds) if budget_seconds is not None else None
    result: dict[str, Any] = {'mode': 'apply' if apply else 'preview', 'projects': {}}
    with cleanup_lock(lock_path):
        for repo in repo_list:
            if deadline is not None and active.clock() >= deadline:
                break
            result['projects'][repo] = _process_repo(repo, apply=apply, runner=active, max_folders=max_folders,
                                                     max_branches=max_branches, deadline=deadline)
    return result


def hourly_round(*, runner: Runner | None = None, settings_path: pathlib.Path | None = None,
                 round_path: pathlib.Path | None = None, lock_path: pathlib.Path | None = None,
                 now: float | None = None) -> dict[str, Any]:
    """Hourly pass: preview by default; [cleanup].enabled = true switches removal on."""
    report = run_cleanup(
        apply=cleanup_enabled(settings_path), runner=runner, max_folders=HOURLY_MAX_FOLDERS,
        max_branches=HOURLY_MAX_BRANCHES, budget_seconds=HOURLY_BUDGET_SECONDS, lock_path=lock_path,
    )
    for pdata in report['projects'].values():
        for line in pdata['logs']:
            print(line, flush=True)
    summary = {'at': time.time() if now is None else float(now), 'mode': report['mode'],
               'projects': {r: {'kept': d['kept'], 'errors': d['errors']} for r, d in report['projects'].items()}}
    c.atomic(c.TASK_CLEANUP_ROUND if round_path is None else pathlib.Path(round_path), json.dumps(summary, sort_keys=True))
    return report


def watch_notify(watch: dict[str, Any], save: Callable[..., None], letter: Callable[..., dict],
                 quiet: set[str], now: float, lead_run_fn: Callable[[str], str | None],
                 *, round_path: pathlib.Path | None = None) -> None:
    """Mail each repository's lead once per kept item+reason, and again only when the reason changes."""
    path = c.TASK_CLEANUP_ROUND if round_path is None else pathlib.Path(round_path)
    try:
        facts = json.loads(path.read_text(encoding='utf-8'))
    except (FileNotFoundError, OSError, ValueError):
        return
    at, projects = facts.get('at'), facts.get('projects')
    if type(at) not in (int, float) or not (0 <= now - float(at) < 3 * 3600) or not isinstance(projects, dict):
        return
    mode = facts.get('mode') if facts.get('mode') in ('preview', 'apply') else 'preview'
    for project, pdata in sorted(projects.items()):
        if not isinstance(project, str) or not isinstance(pdata, dict) or not isinstance(pdata.get('kept'), list):
            continue
        prefix, dprefix = f'task-cleanup:{project}:', f'task-cleanup-dropped:{project}:'
        current, current_drop, pending = set(), set(), []
        for entry in pdata['kept']:
            if not isinstance(entry, dict) or not isinstance(entry.get('item'), str) or not isinstance(entry.get('reason'), str):
                continue
            item, reason = entry['item'], entry['reason']
            ih, rh = hashlib.sha256(item.encode()).hexdigest()[:12], hashlib.sha256(reason.encode()).hexdigest()[:12]
            mark, drop = f'{prefix}{ih}:{rh}', f'{dprefix}{ih}:{rh}'
            current.add(mark)
            current_drop.add(drop)
            if mark not in watch['seen'] and drop not in watch['seen']:
                pending.append((item, reason, mark))
        for old in [k for k in watch['seen'] if k.startswith(prefix) and k not in current]:
            save('seen', old)
        for old in [k for k in watch['seen'] if k.startswith(dprefix) and k not in current_drop]:
            save('seen', old)
        if not pending:
            for old in [k for k in watch['rows'] if k.startswith(prefix)]:
                save('rows', old)
            continue
        run = lead_run_fn(project)
        if not run or run in quiet:
            continue
        marks = sorted(m for _, _, m in pending)
        row_key = prefix + hashlib.sha256('\n'.join(marks).encode()).hexdigest()[:16]
        for old in [k for k in watch['rows'] if k.startswith(prefix) and k != row_key]:
            save('rows', old)
        if row_key in watch['rows'] or row_key in watch['seen']:
            continue
        lines = [f'Finished-job cleanup ({mode}) kept {len(pending)} item(s) in {project}:',
                 *(f'- {item}: {reason}' for item, reason, _ in pending[:40])]
        if len(pending) > 40:
            lines.append(f'... and {len(pending) - 40} more.')
        ref = hashlib.sha256(f'{row_key}:{run}:{int(at)}'.encode()).hexdigest()[:32]
        save('rows', row_key, dict(letter(run, f'Finished-job cleanup kept items ({project})', '\n'.join(lines), ref=ref),
                                   mark=row_key, task_cleanup_marks=marks))


def _format_text(report: dict[str, Any]) -> str:
    lines: list[str] = []
    for repo, pdata in report['projects'].items():
        lines.append(f'Finished-job cleanup ({report["mode"]}): {repo}')
        lines.extend(f"  would remove {r['kind']} {r['name']} commit={r['commit'][:12]} [{r['proof']}]" for r in pdata['would_remove'])
        lines.extend('  ' + line for line in pdata['logs'])
        lines.extend(f"  kept {r['item']}: {r['reason']}" for r in pdata['kept'])
        lines.extend(f'  error: {e}' for e in pdata['errors'])
        if not any(pdata[k] for k in ('would_remove', 'logs', 'kept', 'errors')):
            lines.append('  nothing to remove or keep.')
    return '\n'.join(lines)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) == 3 and args[0] == '--remove-worktree':
        _remove_worktree_locked(pathlib.Path(args[1]), pathlib.Path(args[2]))
        return 0
    rest, applied = c.take_apply(args)
    ap = argparse.ArgumentParser(prog='omctl tasks clean', description=__doc__.splitlines()[0])
    ap.add_argument('project', nargs='?', help='Registered repository (required with apply)')
    ap.add_argument('--json', action='store_true', dest='as_json')
    parsed = ap.parse_args(rest)
    c.require_host(c.DEV_HOST, root=False)
    c.require_owner('omctl tasks clean')
    if applied and not parsed.project:
        raise ValueError('Manual apply requires a registered PROJECT; refusing to apply across all repositories.')
    projects = [wt.registered(parsed.project)] if parsed.project else None
    if applied:
        preview = run_cleanup(projects=projects, apply=False)
        if not parsed.as_json:
            print(_format_text(preview), flush=True)
        report = run_cleanup(projects=projects, apply=True)
    else:
        report = run_cleanup(projects=projects, apply=False)
    print(json.dumps(report, sort_keys=True) if parsed.as_json else _format_text(report))
    return 1 if any(pdata['errors'] for pdata in report['projects'].values()) else 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (CleanupBusy, ReadError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
