"""Hourly and manual cleanup of surely finished task tabs, folders and branches (#438)."""
from __future__ import annotations

import argparse, contextlib, dataclasses, fcntl, hashlib, json, os, pathlib, re, stat, subprocess, sys, time, unicodedata
from typing import Any, Callable

if __name__ == '__main__':
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import om_core as c
import om_pod_reads as pod_reads
import om_settings as settings_mod
import om_worktree as wt

HOURLY_MAX_FOLDERS, HOURLY_MAX_BRANCHES, HOURLY_BUDGET_SECONDS = 5, 10, 120.0
MANUAL_BUDGET_SECONDS = 300.0
OID_RE = re.compile(r'[0-9a-f]{40}(?:[0-9a-f]{24})?\Z')
GITHUB_REMOTE_RE = re.compile(
    r'(?:https://([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)/|'
    r'git@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+):|'
    r'ssh://git@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)/)'
    r'([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?\Z'
)
PROTECTED_PREFIXES = frozenset({'.orca', '.claude'})
PROTECTED_EXACT_FILES = frozenset({'.orca/drops/.gitignore', '.claude/scheduled_tasks.lock'})
GENERIC_EXACT_FILES = frozenset({'.coverage'})
CACHE_DIRS = frozenset({
    '__pycache__', '.pytest_cache', '.mypy_cache', '.ruff_cache', '.hypothesis', '.tox', '.nox',
    'node_modules', '.next', '.nuxt', '.turbo', '.parcel-cache', '.vite', '.svelte-kit', '.astro',
    'test-results', 'playwright-report', 'htmlcov',
})
_EXACT_PARENTS = frozenset(
    str(p) for rel in PROTECTED_EXACT_FILES for p in pathlib.PurePosixPath(rel).parents if str(p) != '.'
)
_GIT_OP_MARKERS = frozenset({
    'rebase-merge', 'rebase-apply', 'sequencer',
    'MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'BISECT_LOG', 'BISECT_START', 'BISECT_NAMES',
})
TASK_BRANCH_PREFIXES = ('om/', 'agent/', 'orca/')
PROTECTED_BRANCH_PREFIXES = ('os/', 'release/', 'train/')


class ReadError(ValueError):
    """Any failed or incomplete read of Git, GitHub, Pod, Orca or /proc."""


class CleanupBusy(ValueError):
    """Another cleanup run already holds the lock."""


class _BudgetExceeded(Exception):
    """Internal signal when the shared cleanup deadline is reached."""


@dataclasses.dataclass
class _Budget:
    clock: Callable[[], float]
    max_folders: int | None = None
    max_branches: int | None = None
    deadline: float | None = None
    folders_done: int = 0
    branches_done: int = 0
    timed_out: bool = False
    capped: bool = False

    def check_time(self) -> None:
        if self.deadline is not None and self.clock() >= self.deadline:
            self.timed_out = True
            raise _BudgetExceeded('Cleanup time budget reached.')

    def remaining(self, default: float = 30.0) -> float:
        if self.deadline is None:
            return default
        rem = self.deadline - self.clock()
        if rem <= 0:
            self.timed_out = True
            raise _BudgetExceeded('Cleanup time budget reached.')
        return min(default, max(1.0, rem))

    def folder_available(self) -> bool:
        if self.max_folders is not None and self.folders_done >= self.max_folders:
            self.capped = True
            return False
        return True

    def branch_available(self) -> bool:
        if self.max_branches is not None and self.branches_done >= self.max_branches:
            self.capped = True
            return False
        return True


def cleanup_enabled(path: pathlib.Path | str | None = None) -> bool:
    """Read [cleanup].enabled fresh from settings; fail closed on invalid settings."""
    target = settings_mod.SETTINGS_PATH if path is None else pathlib.Path(path)
    data = settings_mod.load(target, allow_missing=(path is None and not settings_mod._is_installed()),
                             owner_uid=0 if path is None else None, check_mode=(path is None))
    return bool(data['cleanup']['enabled'])


def _run_owner(argv: list[str], *, timeout: float = 30, env: dict[str, str] | None = None,
               input_text: str | None = None) -> tuple[int, str, str]:
    cmd = c.as_owner(argv) if os.geteuid() == 0 else list(argv)
    try:
        p = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL if input_text is None else None,
            input=input_text,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, timeout=timeout, env=env if os.geteuid() != 0 else None,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ReadError(f'Command {argv[0]} failed: {exc}') from None
    return p.returncode, p.stdout, p.stderr


def _parse_json(raw: str, what: str) -> Any:
    try:
        return pod_reads.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise ReadError(f'{what} returned invalid JSON: {exc}') from None


def _state_read(*args: str, budget: _Budget | None = None) -> dict[str, Any]:
    if budget is not None:
        budget.check_time()
    if os.geteuid() == 0:
        import om_cleanup_state as cs
        fn = {
            'role-reservations': lambda: cs.role_snapshot(args[1]),
            'presentation': lambda: cs.presentation_records(args[1]),
            'terminal-cwds': cs.terminal_cwds,
            'folder-procs': lambda: cs.folder_procs(args[1]),
        }[args[0]]
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            raise ReadError(f'State read {args[0]} failed: {exc}') from None
    timeout = budget.remaining(30.0) if budget is not None else 30.0
    try:
        p = subprocess.run(
            ['sudo', '-n', '/usr/bin/python3', '-I', str(c.INSTALLED / 'lib/om_cleanup_state.py'), *args],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ReadError(f'State read {args[0]} failed: {exc}') from None
    if p.returncode != 0 or not isinstance(data := _parse_json(p.stdout, args[0]), dict):
        raise ReadError(f'State read {args[0]} failed (exit {p.returncode}).')
    return data


def _default_roles(repo: str) -> dict[str, Any]:
    snap = _state_read('role-reservations', repo)
    if (not isinstance(snap.get('roles'), dict) or not isinstance(snap.get('branches'), dict)
            or any(not isinstance(k, str) or not isinstance(v, str)
                   for d in (snap['roles'], snap['branches']) for k, v in d.items())):
        raise ReadError('Role reservations returned malformed data.')
    return snap


def _default_presentation(repo: str) -> list[dict[str, Any]]:
    data = _state_read('presentation', repo)
    recs = data.get('records')
    if not isinstance(recs, list) or any(not isinstance(r, dict) for r in recs):
        raise ReadError('Presentation records returned malformed data.')
    return recs


def _validate_cwd_map(data: Any) -> dict[str, list[dict]]:
    terminals = data.get('terminals') if isinstance(data, dict) else None
    if not isinstance(terminals, dict):
        raise ReadError('Orca terminal process cwds returned malformed data.')
    for handle, procs in terminals.items():
        if not isinstance(handle, str) or not handle or not isinstance(procs, list):
            raise ReadError('Orca terminal process cwds returned malformed data.')
        for item in procs:
            if (not isinstance(item, dict)
                    or (item.get('pane') is not None and not isinstance(item.get('pane'), str))
                    or not isinstance(item.get('cwd'), str) or not item['cwd'].startswith('/')):
                raise ReadError('Orca terminal process cwds returned malformed data.')
    return terminals


def _default_cwds() -> dict[str, list[dict]]:
    return _validate_cwd_map(_state_read('terminal-cwds'))


def _default_folder_procs(dest: pathlib.Path) -> dict[str, Any]:
    data = _state_read('folder-procs', str(dest))
    pids = data.get('pids')
    socket_held = data.get('socket_held', False)
    if (not isinstance(pids, list) or any(type(p) is not int or p <= 0 for p in pids)
            or type(socket_held) is not bool):
        raise ReadError('Folder processes returned malformed data.')
    return {'pids': pids, 'socket_held': socket_held}


def _default_enforce_contract() -> None:
    import om_project_contract as contract
    contract.enforce(contract.WORKTREE_MUTATION)


@dataclasses.dataclass
class Runner:
    run_owner: Callable[..., tuple[int, str, str]] = _run_owner
    read_roles: Callable[[str], dict[str, Any]] = _default_roles
    read_presentation: Callable[[str], list[dict[str, Any]]] = _default_presentation
    read_terminal_cwds: Callable[[], dict[str, list[dict]]] = _default_cwds
    read_folder_procs: Callable[[pathlib.Path], Any] = _default_folder_procs
    read_pod: Callable[[dict[str, str] | None], tuple[int, str]] | None = None
    read_orca_terminals: Callable[[], dict[str, Any]] | None = None
    read_orca_agents: Callable[[], dict[str, Any]] | None = None
    close_orca_tab: Callable[[str], None] | None = None
    remove_worktree: Callable[[pathlib.Path, pathlib.Path], None] | None = None
    gh_api: Callable[..., Any] | None = None
    assert_not_role: Callable[[str, pathlib.Path], None] | None = None
    enforce_contract: Callable[[], Any] | None = None
    ensure_owner_lock: Callable[[pathlib.Path], None] | None = None
    clock: Callable[[], float] = time.monotonic

    def _call_owner(self, argv: list[str], *, timeout: float = 30.0, env: dict[str, str] | None = None,
                    input_text: str | None = None, budget: _Budget | None = None) -> tuple[int, str, str]:
        eff = budget.remaining(timeout) if budget is not None else timeout
        if input_text is None:
            return self.run_owner(argv, timeout=eff, env=env)
        return self.run_owner(argv, timeout=eff, env=env, input_text=input_text)

    def check_contract(self) -> None:
        if self.enforce_contract is not None:
            self.enforce_contract()
        else:
            _default_enforce_contract()

    def ensure_lock_as_owner(self, target: pathlib.Path, *, budget: _Budget | None = None) -> None:
        if self.ensure_owner_lock is not None:
            self.ensure_owner_lock(target)
            return
        rc, out, err = self._call_owner(
            ['/usr/bin/python3', '-I', str(c.INSTALLED / 'lib/om_task_cleanup.py'),
             '--internal-ensure-lock', str(target)],
            timeout=30.0, budget=budget,
        )
        if rc != 0:
            raise ReadError((err or out).strip() or f'Owner lock creation failed for {target} (exit {rc}).')

    def _orca(self, *words: str, budget: _Budget | None = None) -> dict[str, Any]:
        from om_orca_names import local_orca_env
        rc, out, err = self._call_owner(['orca-ide', *words, '--json'], timeout=30.0,
                                        env=local_orca_env(), budget=budget)
        if rc != 0:
            raise ReadError(f'Orca {words[0]} {words[1]} failed (exit {rc}): {(err or out).strip()[:120]}')
        reply = _parse_json(out, f'Orca {words[0]} {words[1]}')
        if not isinstance(reply, dict) or reply.get('ok') is not True:
            raise ReadError(f'Orca {words[0]} {words[1]} was not accepted.')
        return reply

    def pod_all(self, env: dict[str, str] | None = None, *, budget: _Budget | None = None) -> tuple[int, str]:
        if budget is not None:
            budget.check_time()
        if self.read_pod is not None:
            return self.read_pod(env)
        rc, out, _ = self._call_owner([c.pod_bin(), 'status', '--all', '--json'], timeout=30.0,
                                      env=wt._canonical_pod_env() if env is None else env, budget=budget)
        return rc, out

    def orca_terminals(self, *, budget: _Budget | None = None) -> dict[str, Any]:
        if budget is not None:
            budget.check_time()
        if self.read_orca_terminals is not None:
            return self.read_orca_terminals()
        from om_orca_names import ORCA_SNAPSHOT_LIMIT
        res = self._orca('terminal', 'list', '--environment', 'local', '--limit',
                         str(ORCA_SNAPSHOT_LIMIT), budget=budget).get('result')
        if not isinstance(res, dict):
            raise ReadError('Orca terminal list result missing.')
        return res

    def orca_agents(self, *, budget: _Budget | None = None) -> dict[str, Any]:
        if budget is not None:
            budget.check_time()
        if self.read_orca_agents is not None:
            return self.read_orca_agents()
        res = self._orca('agent', 'list', '--environment', 'local', budget=budget).get('result')
        if not isinstance(res, dict):
            raise ReadError('Orca agent list result missing.')
        return res

    def close_tab(self, handle: str, *, budget: _Budget | None = None) -> None:
        if budget is not None:
            budget.check_time()
        if self.close_orca_tab is not None:
            self.close_orca_tab(handle)
        else:
            self._orca('terminal', 'close', '--environment', 'local', '--terminal', handle, '--tab', budget=budget)

    def git(self, repo_dir: pathlib.Path, *args: str, timeout: float = 30.0,
            input_text: str | None = None, budget: _Budget | None = None) -> tuple[int, str, str]:
        return self._call_owner(['git', '-C', str(repo_dir), *args], timeout=timeout,
                                input_text=input_text, budget=budget)

    def remove_wt(self, root: pathlib.Path, dest: pathlib.Path, *, budget: _Budget | None = None) -> None:
        if budget is not None:
            budget.check_time()
        if self.remove_worktree is not None:
            self.remove_worktree(root, dest)
        elif os.geteuid() == 0:
            rc, out, err = self._call_owner(
                ['/usr/bin/python3', '-I', str(c.INSTALLED / 'lib/om_task_cleanup.py'),
                 '--internal-remove-worktree', str(root), str(dest)],
                timeout=60.0, budget=budget,
            )
            if rc != 0:
                raise ValueError((err or out).strip() or f'worktree remove failed (exit {rc})')
        else:
            _remove_worktree_direct(root, dest, runner=self, budget=budget)

    def github(self, endpoint: str, *, paginate: bool = False, hostname: str = 'github.com',
               budget: _Budget | None = None) -> Any:
        if budget is not None:
            budget.check_time()
        if self.gh_api is not None:
            try:
                return self.gh_api(endpoint, paginate=paginate, hostname=hostname)
            except TypeError:
                return self.gh_api(endpoint, paginate=paginate)
        argv = ['gh', 'api', '--hostname', hostname, *(['--paginate', '--slurp'] if paginate else []), endpoint]
        rc, out, err = self._call_owner(argv, timeout=30.0, budget=budget)
        if rc != 0:
            raise ReadError(f'GitHub API {endpoint} failed (exit {rc}): {(err or out).strip()[:120]}')
        data = _parse_json(out, f'GitHub API {endpoint}')
        if not paginate:
            return data
        if not isinstance(data, list) or any(not isinstance(page, list) for page in data):
            raise ReadError(f'GitHub API {endpoint} returned malformed paginated data.')
        return [item for page in data for item in page]


def _remove_worktree_direct(root: pathlib.Path, dest: pathlib.Path, *,
                            runner: Runner | None = None, budget: _Budget | None = None) -> None:
    """Enforce workspace contract and remove a worktree while caller already holds its checkout lock."""
    if runner is not None:
        runner.check_contract()
    else:
        _default_enforce_contract()
    timeout = budget.remaining(60.0) if budget is not None else 60.0
    if runner is not None:
        rc, out, err = runner.git(root, 'worktree', 'remove', '--', str(dest), timeout=timeout, budget=budget)
    else:
        rc, out, err = _run_owner(['git', '-C', str(root), 'worktree', 'remove', '--', str(dest)], timeout=timeout)
    if rc != 0:
        raise ValueError((err or out).strip() or f'git worktree remove failed (exit {rc})')


def _remove_worktree_locked(root: pathlib.Path, dest: pathlib.Path) -> None:
    """Enforce contract, acquire Pod checkout locks, and remove a worktree."""
    _default_enforce_contract()
    with wt._pod_checkout_locks(dest):
        rc, out, err = _run_owner(['git', '-C', str(root), 'worktree', 'remove', '--', str(dest)], timeout=60.0)
        if rc != 0:
            raise ValueError((err or out).strip() or f'git worktree remove failed (exit {rc})')


def _expected_owner_uid_gid() -> tuple[int, int]:
    if os.geteuid() == 0:
        try:
            return c.uidgid()
        except KeyError as exc:
            raise ReadError(f'Cannot resolve owner uid/gid: {exc}') from None
    return os.geteuid(), os.getegid()


def _open_pinned_dir(parent: pathlib.Path, *, create: bool, owner_uid: int, owner_gid: int) -> int:
    if not parent.is_absolute() or '..' in parent.parts:
        raise ReadError(f'Unsafe lock directory path: {parent}')
    home_parts = c.HOME.parts
    cur_fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    cur_path = pathlib.Path('/')
    try:
        for part in parent.parts[1:]:
            cur_path = cur_path / part
            under_home = cur_path.parts[:len(home_parts)] == home_parts
            try:
                nfd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=cur_fd)
            except FileNotFoundError:
                if not create or os.geteuid() == 0:
                    raise
                try:
                    os.mkdir(part, 0o700, dir_fd=cur_fd)
                except FileExistsError:
                    pass
                nfd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=cur_fd)
            os.close(cur_fd)
            cur_fd = nfd
            st = os.fstat(cur_fd)
            if not stat.S_ISDIR(st.st_mode):
                raise ReadError(f'Lock path component is not a directory: {cur_path}')
            if under_home:
                if st.st_uid != owner_uid or (st.st_mode & 0o002) or ((st.st_mode & 0o020) and st.st_gid != owner_gid):
                    raise ReadError(f'Unsafe owner lock directory: {cur_path}')
            else:
                if st.st_uid not in (0, owner_uid):
                    raise ReadError(f'Unsafe ancestor lock directory owner: {cur_path}')
                if (st.st_mode & 0o002) and not (st.st_mode & stat.S_ISVTX):
                    raise ReadError(f'Unsafe world-writable ancestor lock directory: {cur_path}')
        return cur_fd
    except Exception:
        os.close(cur_fd)
        raise


def _open_pinned_lock_fd(target: pathlib.Path, *, runner: Runner | None = None,
                         budget: _Budget | None = None) -> int:
    owner_uid, owner_gid = _expected_owner_uid_gid()
    is_root = os.geteuid() == 0

    def _attempt() -> int:
        dir_fd = _open_pinned_dir(target.parent, create=(not is_root), owner_uid=owner_uid, owner_gid=owner_gid)
        try:
            if is_root:
                fd = os.open(target.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
            else:
                fd = os.open(target.name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dir_fd)
        finally:
            os.close(dir_fd)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != owner_uid or (info.st_mode & 0o022)):
                raise ReadError(f'Unsafe lock file: {target}')
        except Exception:
            os.close(fd)
            raise
        return fd

    try:
        return _attempt()
    except FileNotFoundError:
        if not is_root:
            raise ReadError(f'Cannot open lock file {target}: missing after create.') from None
        active = Runner() if runner is None else runner
        active.ensure_lock_as_owner(target, budget=budget)
        try:
            return _attempt()
        except OSError as exc:
            raise ReadError(f'Cannot open lock file {target}: {exc}') from None
    except OSError as exc:
        raise ReadError(f'Cannot open lock file {target}: {exc}') from None


def _allowed_owner_lock_target(target: pathlib.Path) -> bool:
    if not target.is_absolute() or '..' in target.parts:
        return False
    if target == c.HOME / '.local/state/om/task-cleanup.lock':
        return True
    if target.name.startswith('checkout-') and target.name.endswith('.lock') and target.parent.name == 'run-locks':
        return any(target.parent.parent == home for home in wt._pod_state_homes())
    return False


def _ensure_owner_lock_file(target: pathlib.Path) -> None:
    if os.geteuid() == 0:
        raise ReadError('Refusing to create owner lock file as root.')
    if not _allowed_owner_lock_target(target):
        raise ValueError(f'Refusing lock path outside registered cleanup/Pod lock locations: {target}')
    fd = _open_pinned_lock_fd(target)
    os.close(fd)


@contextlib.contextmanager
def cleanup_lock(lock_path: pathlib.Path | None = None, *, runner: Runner | None = None,
                 budget: _Budget | None = None):
    target = (c.HOME / '.local/state/om/task-cleanup.lock') if lock_path is None else pathlib.Path(lock_path)
    fd = _open_pinned_lock_fd(target, runner=runner, budget=budget)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CleanupBusy('Another finished-job cleanup run is already active.') from None
        yield
    finally:
        os.close(fd)


@contextlib.contextmanager
def _hold_pod_checkout_locks(dest: pathlib.Path, runner: Runner, *, budget: _Budget | None = None):
    """Hold Pod's per-checkout lock(s) pinned from `/` through final boundary validation and removal."""
    if dest.is_symlink():
        raise ReadError(f'Refusing worktree symlink: {dest}')
    try:
        resolved = dest.resolve()
    except OSError as exc:
        raise ReadError(f'Pod checkout lock target could not be resolved ({exc}).') from None
    key = hashlib.sha256(os.fsencode(resolved)).hexdigest()
    fds: list[int] = []
    seen_inodes: set[tuple[int, int]] = set()
    try:
        for state_home in wt._pod_state_homes():
            lock_file = state_home / 'run-locks' / f'checkout-{key}.lock'
            fd = _open_pinned_lock_fd(lock_file, runner=runner, budget=budget)
            st = os.fstat(fd)
            inode_key = (st.st_dev, st.st_ino)
            if inode_key in seen_inodes:
                os.close(fd)
                continue
            seen_inodes.add(inode_key)
            fds.append(fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise CleanupBusy('A Pod command holds the checkout lock for this worktree') from None
            except OSError as exc:
                raise ReadError(f'Pod checkout lock could not be acquired ({exc}).') from None
        yield
    finally:
        for fd in reversed(fds):
            with contextlib.suppress(OSError):
                os.close(fd)


def _is_allowed_ignored_file(rel: str, info: os.stat_result) -> bool:
    parts = pathlib.PurePosixPath(rel).parts
    if not parts:
        return False
    # Protected prefixes take strict precedence over every generic cache rule.
    if parts[0] in PROTECTED_PREFIXES:
        return rel in PROTECTED_EXACT_FILES and stat.S_ISREG(info.st_mode)
    if rel in GENERIC_EXACT_FILES:
        return stat.S_ISREG(info.st_mode)
    if parts[-1].endswith(('.pyc', '.pyo')):
        return True
    return any(p in CACHE_DIRS or p.endswith('.egg-info') for p in parts)


def _first_non_cache(dest: pathlib.Path, relpath: str) -> str | None:
    rel = relpath.rstrip('/')
    if not rel:
        return relpath
    parts = pathlib.PurePosixPath(rel).parts
    full = dest / rel
    try:
        info = full.lstat()
    except OSError:
        return rel
    if stat.S_ISLNK(info.st_mode):
        if parts[0] in PROTECTED_PREFIXES:
            return rel
        return None if any(p in CACHE_DIRS or p.endswith('.egg-info') for p in parts[:-1]) else rel
    if not stat.S_ISDIR(info.st_mode):
        return None if _is_allowed_ignored_file(rel, info) else rel
    # Directory entry:
    if parts[0] not in PROTECTED_PREFIXES:
        if any(p in CACHE_DIRS or p.endswith('.egg-info') for p in parts):
            return None
        return rel
    # Protected prefix directory (.orca, .orca/drops, .claude): only exact regular files allowed.
    if rel not in _EXACT_PARENTS:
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
                if crel in _EXACT_PARENTS:
                    stack.append(child)
                    continue
                return crel
            if crel not in PROTECTED_EXACT_FILES or not stat.S_ISREG(cinfo.st_mode):
                return crel
    return None


def check_cleanliness(dest: pathlib.Path, runner: Runner, *, budget: _Budget | None = None) -> str | None:
    rc, out, err = runner.git(
        dest, 'status', '--porcelain=v1', '-z', '--untracked-files=all', '--ignored=matching',
        '--ignore-submodules=none', budget=budget,
    )
    if rc != 0 or err.strip():
        raise ReadError(f'git status failed or incomplete in {dest}: {(err or out).strip()[:120]}')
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
    if first_ign is not None:
        return f'ignored non-cache file: {first_ign}'

    # Reject hidden index flags (--assume-unchanged / --skip-worktree), matching om_retention.py:1333.
    rc_ls, out_ls, err_ls = runner.git(dest, 'ls-files', '-v', '-z', budget=budget)
    if rc_ls != 0 or err_ls.strip():
        raise ReadError(f'git ls-files -v failed in {dest}: {(err_ls or out_ls).strip()[:120]}')
    for entry in out_ls.split('\0'):
        if not entry:
            continue
        if len(entry) < 3 or entry[1] != ' ':
            raise ReadError(f'Malformed git ls-files -v entry in {dest}.')
        if entry[0] != 'H':
            return f'hidden index flag ({entry[0]}): {entry[2:]}'

    # Inspect submodules explicitly if .gitmodules or any gitlink (160000) is present.
    rc_st, out_st, err_st = runner.git(dest, 'ls-files', '--stage', '-z', budget=budget)
    if rc_st != 0 or err_st.strip():
        raise ReadError(f'git ls-files --stage failed in {dest}: {(err_st or out_st).strip()[:120]}')
    has_gitlink = any(e.startswith('160000 ') for e in out_st.split('\0') if e)
    if (dest / '.gitmodules').exists() or has_gitlink:
        rc_sub, out_sub, err_sub = runner.git(dest, 'submodule', 'status', '--recursive', budget=budget)
        if rc_sub != 0 or err_sub.strip():
            raise ReadError(f'git submodule status failed in {dest}: {(err_sub or out_sub).strip()[:120]}')
        for line in out_sub.splitlines():
            if not line:
                continue
            marker = line[0]
            parts = line[1:].strip().split()
            sub_rel = parts[1] if len(parts) > 1 else line.strip()
            if marker != ' ':
                return f'submodule not clean ({marker}): {sub_rel}'
            sub_dir = dest / sub_rel
            if sub_dir.is_dir() and (sub_dir / '.git').exists():
                sub_reason = check_cleanliness(sub_dir, runner, budget=budget)
                if sub_reason:
                    return f'submodule {sub_rel}: {sub_reason}'
    return None


def _worktree_gitdir(dest: pathlib.Path) -> pathlib.Path:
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
        if not gd.is_dir():
            raise ReadError(f'Worktree gitdir missing: {gd}')
        return gd
    except OSError as exc:
        raise ReadError(f'Cannot inspect Git metadata for {dest}: {exc}') from None


def _in_progress_git_branches(root: pathlib.Path, wt_rows: list[dict]) -> set[str]:
    """Collect branches currently being rebased or bisected in any worktree."""
    found: set[str] = set()
    gitdirs: list[pathlib.Path] = []
    if (root / '.git').is_dir():
        gitdirs.append(root / '.git')
    for row in wt_rows:
        w = row.get('worktree')
        if not isinstance(w, str) or w == str(root):
            continue
        p = pathlib.Path(w)
        if not p.is_symlink() and (p / '.git').is_file():
            with contextlib.suppress(ReadError):
                gitdirs.append(_worktree_gitdir(p))
    for gd in gitdirs:
        for rel in ('rebase-merge/head-name', 'rebase-apply/head-name', 'BISECT_START'):
            fp = gd / rel
            if fp.is_file() and not fp.is_symlink():
                with contextlib.suppress(OSError):
                    val = fp.read_text(encoding='utf-8').strip()
                    if val.startswith('refs/heads/'):
                        found.add(val.removeprefix('refs/heads/'))
                    elif rel == 'BISECT_START' and val and not val.startswith('refs/'):
                        found.add(val)
    return found


def check_git_locks(root: pathlib.Path, dest: pathlib.Path | None, wt_row: dict | None, branch: str | None) -> str | None:
    if wt_row and wt_row.get('locked'):
        r = wt_row['locked']
        return f'Git worktree locked ({r if isinstance(r, str) else "locked"})'
    if dest is not None:
        gd = _worktree_gitdir(dest)
        try:
            names = sorted(p.name for p in gd.iterdir())
        except OSError as exc:
            raise ReadError(f'Cannot inspect Git metadata for {dest}: {exc}') from None
        for name in names:
            if name == 'locked' or name.endswith('.lock'):
                return f'Git lock present ({name})'
            if name in _GIT_OP_MARKERS:
                return f'Git operation in progress ({name})'
    for rel in ('packed-refs.lock', 'shallow.lock'):
        if (root / '.git' / rel).exists():
            return f'Git lock present ({rel})'
    if branch and (root / '.git/refs/heads' / (branch + '.lock')).exists():
        return f'Git branch lock present ({branch}.lock)'
    return None


def _is_protected_branch(branch: str, protected_branches: set[str]) -> bool:
    import om_coordinator_launch as launch
    return (branch in protected_branches
            or branch.startswith(PROTECTED_BRANCH_PREFIXES)
            or launch.is_reserved_role_branch(branch))


def _is_task_branch(branch: str, tip_sha: str, pr_by_sha: dict[str, list[int]]) -> bool:
    return branch.startswith(TASK_BRANCH_PREFIXES) or bool(pr_by_sha.get(tip_sha))


def _excluded_worktree(repo: str, root: pathlib.Path, dest: pathlib.Path, branch: str | None,
                       roles: dict, protected_branches: set[str]) -> bool:
    import om_coordinator_launch as launch
    return (dest == root or dest.parent != c.HOME / 'worktrees' / repo or dest.name in ('lead', 'director', 'analysts')
            or launch._is_analysts_root_path(dest) or launch._is_under_analysts_root(dest) or str(dest) in roles['roles']
            or (branch is not None and _is_protected_branch(branch, protected_branches))
            or launch.reserved_role_worktree_reason(dest, branch=branch, worktrees_root=c.HOME / 'worktrees') is not None)


def _excluded_branch(branch: str, protected_branches: set[str]) -> bool:
    return _is_protected_branch(branch, protected_branches)


def _explicit_branch(root: pathlib.Path, requested: str, runner: Runner, *, budget: _Budget | None = None) -> str:
    has_line_boundary = bool(requested) and requested.splitlines() != [requested]
    if (not requested or requested.startswith('-') or has_line_boundary
            or any(unicodedata.category(ch) == 'Cc' for ch in requested)):
        raise ValueError('Unsafe Git branch name: ' + repr(requested))
    rc0, out0, err0 = runner.git(root, 'rev-parse', '--git-dir', budget=budget)
    if rc0 != 0:
        detail = ': ' + (err0 or out0).strip()[:120] if (err0 or out0).strip() else f' (Git exit {rc0})'
        raise ReadError('Cannot inspect canonical Git repository while validating branch' + detail)
    rc1, out1, err1 = runner.git(root, 'check-ref-format', '--branch', requested, budget=budget)
    validated = out1.strip()
    if rc1 != 0:
        detail = ': ' + (err1 or out1).strip()[:120] if (err1 or out1).strip() else f' (Git exit {rc1})'
        raise ValueError('Invalid Git branch name: ' + repr(requested) + detail)
    if validated != requested:
        raise ValueError('Git branch shorthand is not allowed; name the literal branch: ' + repr(validated))
    return requested


def _read_pod(runner: Runner, *, budget: _Budget | None = None) -> list[pod_reads.Row]:
    envs: list[dict[str, str]] = [wt._canonical_pod_env()]
    if os.geteuid() != 0:
        alt = wt._caller_alt_pod_env()
        if alt is not None:
            envs.append(alt)
    merged: list[pod_reads.Row] = []
    seen: set[tuple[str, str, str]] = set()
    for env in envs:
        try:
            rows = pod_reads.objectives(*runner.pod_all(env, budget=budget))
        except (pod_reads.Problem, ValueError, TypeError) as exc:
            raise ReadError(f'Pod status unreadable: {exc}') from None
        for row in rows:
            if row.problem is not None:
                raise ReadError(f'Pod objective {row.objective} ({row.repository}) unreadable: {row.problem}')
            k = (pod_reads.key(row.repository), row.objective, row.worktree or '')
            if k not in seen:
                seen.add(k)
                merged.append(row)
    return merged


def _pod_repo_matches(row_repo: str, repo_slug: str) -> bool:
    return bool(row_repo) and pod_reads.key(row_repo).lower() == pod_reads.key(repo_slug).lower()


def _pod_blocks(pod_rows: list[pod_reads.Row], repo_slug: str, dest: pathlib.Path | None,
                branch: str | None, pr_num: int | None = None) -> str | None:
    for r in pod_rows:
        if dest is not None and r.worktree and wt._path_matches(r.worktree, dest):
            return f'open Pod objective {r.objective}'
        if _pod_repo_matches(r.repository, repo_slug) and branch and r.branch == branch:
            return f'open Pod objective {r.objective} on branch {branch}'
        if _pod_repo_matches(r.repository, repo_slug) and pr_num is not None and r.pr == pr_num:
            return f'open Pod objective {r.objective} on PR #{pr_num}'
    return None


def _parse_github_remote(url: str) -> tuple[str, str] | None:
    m = GITHUB_REMOTE_RE.fullmatch(url.strip())
    if not m:
        return None
    host = (m.group(1) or m.group(2) or m.group(3)).lower()
    slug = m.group(4)
    return host, slug


def _verify_origin_identity(root: pathlib.Path, runner: Runner, *,
                            budget: _Budget | None = None) -> tuple[str, str]:
    rc1, fetch_cfg, err1 = runner.git(root, 'config', '--get-all', 'remote.origin.url', budget=budget)
    fetch_urls = [l.strip() for l in fetch_cfg.splitlines() if l.strip()] if rc1 == 0 else []
    if rc1 != 0 or len(fetch_urls) != 1:
        raise ReadError(f'Origin fetch URL of {root} is missing or ambiguous: {err1.strip()[:120]}')
    parsed = _parse_github_remote(fetch_urls[0])
    if parsed is None:
        raise ReadError(f'Origin of {root} is not a verified GitHub remote: {fetch_urls[0][:120]}')
    host, slug = parsed

    rc_pu, pu_out, _ = runner.git(root, 'config', '--get-all', 'remote.origin.pushurl', budget=budget)
    if rc_pu == 0:
        push_cfg = [l.strip() for l in pu_out.splitlines() if l.strip()]
        if len(push_cfg) != 1:
            raise ReadError(f'Origin of {root} has multiple push URLs.')
        pu_parsed = _parse_github_remote(push_cfg[0])
        if pu_parsed is None or (pu_parsed[0], pu_parsed[1].lower()) != (host, slug.lower()):
            raise ReadError(f'Origin pushurl of {root} does not match fetch repository {host}/{slug}.')
    elif rc_pu != 1:
        raise ReadError(f'Cannot read remote.origin.pushurl for {root}.')

    rc_ef, ef_out, err_ef = runner.git(root, 'remote', 'get-url', '--all', 'origin', budget=budget)
    rc_ep, ep_out, err_ep = runner.git(root, 'remote', 'get-url', '--push', '--all', 'origin', budget=budget)
    eff_fetch = [l.strip() for l in ef_out.splitlines() if l.strip()] if rc_ef == 0 else []
    eff_push = [l.strip() for l in ep_out.splitlines() if l.strip()] if rc_ep == 0 else []
    if rc_ef != 0 or len(eff_fetch) != 1 or rc_ep != 0 or len(eff_push) != 1:
        raise ReadError(f'Origin effective fetch/push URLs are unreadable or ambiguous: {(err_ef or err_ep).strip()[:120]}')
    if eff_push[0] != eff_fetch[0]:
        ep_parsed = _parse_github_remote(eff_push[0])
        if ep_parsed is None or (ep_parsed[0], ep_parsed[1].lower()) != (host, slug.lower()):
            raise ReadError(f'Origin push target {eff_push[0][:120]} does not match fetch repository {host}/{slug}.')
    else:
        ep_parsed = _parse_github_remote(eff_push[0])
        if ep_parsed is not None and (ep_parsed[0], ep_parsed[1].lower()) != (host, slug.lower()):
            raise ReadError(f'Origin rewritten target {eff_push[0][:120]} does not match {host}/{slug}.')
        if ep_parsed is None:
            # Local test redirect via url.<bare>.insteadOf: reject any pushInsteadOf override.
            rc_pio, pio_out, _ = runner.git(root, 'config', '--get-regexp', r'^url\..*\.pushinsteadof$', budget=budget)
            if rc_pio == 0 and pio_out.strip():
                raise ReadError(f'Origin of {root} has a pushInsteadOf override.')
            if rc_pio not in (0, 1):
                raise ReadError(f'Cannot inspect pushInsteadOf config for {root}.')
    return host, slug


def _batch_object_type(root: pathlib.Path, oid: str, runner: Runner, *, budget: _Budget | None = None) -> str:
    rc, out, err = runner.git(root, 'cat-file', '--batch-check=%(objecttype)',
                              input_text=f'{oid}\n', budget=budget)
    if rc != 0 or err.strip():
        raise ReadError(f'git cat-file --batch-check failed for {oid}: {(err or out).strip()[:120]}')
    lines = [l.strip() for l in out.splitlines() if l.strip()]
    if len(lines) != 1:
        raise ReadError(f'Malformed git cat-file --batch-check output for {oid}.')
    line = lines[0]
    if line == f'{oid} missing':
        return 'missing'
    if line in ('commit', 'tree', 'blob', 'tag'):
        return line
    raise ReadError(f'Unexpected git cat-file --batch-check output for {oid}: {line[:80]}')


def _parse_worktree_porcelain(porc: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    cur: dict[str, Any] | None = None
    for raw in porc.splitlines():
        if not raw.strip():
            if cur is not None:
                rows.append(cur)
                cur = None
            continue
        if raw.startswith('worktree '):
            if cur is not None:
                raise ReadError('Malformed git worktree list output (missing block separator).')
            wpath = raw[9:]
            if not wpath.startswith('/') or wpath in seen_paths:
                raise ReadError(f'Malformed or duplicate worktree path in porcelain: {wpath!r}')
            seen_paths.add(wpath)
            cur = {'worktree': wpath}
            continue
        if cur is None:
            raise ReadError('Malformed git worktree list output (entry before worktree header).')
        if raw.startswith('HEAD '):
            oid = raw[5:].strip()
            if not OID_RE.fullmatch(oid):
                raise ReadError(f'Malformed HEAD OID in worktree list: {oid!r}')
            cur['HEAD'] = oid
        elif raw.startswith('branch '):
            cur['branch'] = raw[7:].strip()
        elif raw in ('bare', 'detached'):
            cur[raw] = True
        elif raw == 'locked':
            cur['locked'] = True
        elif raw.startswith('locked '):
            cur['locked'] = raw[7:]
        elif raw == 'prunable':
            cur['prunable'] = True
        elif raw.startswith('prunable '):
            cur['prunable'] = raw[9:]
        else:
            raise ReadError(f'Unexpected line in git worktree list --porcelain: {raw[:80]}')
    if cur is not None:
        rows.append(cur)
    if not rows:
        raise ReadError('Empty git worktree list output.')
    for row in rows:
        if not row.get('bare') and 'HEAD' not in row:
            raise ReadError(f"Worktree {row['worktree']} missing HEAD in porcelain output.")
    return rows


def _read_local_refs(root: pathlib.Path, runner: Runner, *,
                     budget: _Budget | None = None) -> tuple[dict[str, str], dict[str, str]]:
    rc, refs, err = runner.git(root, 'for-each-ref', '--format=%(objectname)%09%(refname)%09%(symref)',
                               'refs/heads', budget=budget)
    if rc != 0 or err.strip():
        raise ReadError(f'git for-each-ref failed: {(err or refs).strip()[:120]}')
    local_branches: dict[str, str] = {}
    symref_branches: dict[str, str] = {}
    for line in refs.splitlines():
        if not line.strip():
            continue
        parts = line.split('\t')
        if len(parts) != 3:
            raise ReadError('Malformed git for-each-ref output.')
        oid, refname, symref = parts
        if not OID_RE.fullmatch(oid) or not refname.startswith('refs/heads/'):
            raise ReadError('Malformed git for-each-ref entry.')
        name = refname.removeprefix('refs/heads/')
        if not name:
            raise ReadError('Empty branch name in git for-each-ref output.')
        if symref:
            symref_branches[name] = symref
        else:
            local_branches[name] = oid
    return local_branches, symref_branches


def _is_verified_coordinator_terminal(row: dict[str, Any], dest: pathlib.Path,
                                      presentation: list[dict[str, Any]]) -> bool:
    handle = row['handle']
    for rec in presentation:
        if (rec.get('role') == 'coordinator'
                and isinstance(rec.get('worktree'), str) and wt._path_matches(rec['worktree'], dest)
                and rec.get('terminal') == handle):
            return True
    try:
        import om_coordinator_launch as launch
        from om_roles_thin import read_status_file
        status_path = launch.coordinator_status_path(str(dest), handle)
        rec = read_status_file(status_path)
        if launch._valid_coordinator_record(rec):
            term = rec.get('terminal') or {}
            if term.get('handle') == handle and isinstance(term.get('worktreePath'), str) and wt._path_matches(term['worktreePath'], dest):
                return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _validate_orca_terminals(terms: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    from om_admin_fam_pod import complete_local_scope, is_processless_disconnected_terminal
    from om_start_ready import _valid_inventory_paging

    rows = terms.get('terminals') if isinstance(terms, dict) else None
    if (not isinstance(rows, list)
            or terms.get('truncated') is not False
            or terms.get('nextCursor') is not None
            or type(terms.get('totalCount')) is not int
            or terms['totalCount'] != len(rows)
            or not _valid_inventory_paging(terms, rows)
            or not complete_local_scope(terms.get('hostScope') or {})):
        raise ReadError('Orca terminal list is incomplete or truncated.')
    seen_handles: set[str] = set()
    local: list[dict[str, Any]] = []
    by_tab: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ReadError('Orca terminal list contains a malformed row.')
        host = row.get('executionHostId')
        if host is not None:
            if not isinstance(host, str) or not host:
                raise ReadError('Orca terminal list contains a malformed host.')
            if host != 'local':
                continue
        handle = row.get('handle')
        connected = row.get('connected')
        orphaned = row.get('orphaned')
        wpath = row.get('worktreePath')
        cwd = row.get('cwd')
        tab_id = row.get('tabId')
        leaf_id = row.get('leafId')
        if (not isinstance(handle, str) or not handle or handle in seen_handles
                or type(connected) is not bool
                or (orphaned is not None and type(orphaned) is not bool)
                or (wpath is not None and not isinstance(wpath, str))
                or (cwd is not None and not isinstance(cwd, str))
                or (tab_id is not None and not isinstance(tab_id, str))
                or (leaf_id is not None and not isinstance(leaf_id, str))):
            raise ReadError('Orca terminal list contains a malformed local terminal row.')
        seen_handles.add(handle)
        is_proc_less = (
            {'ptyId', 'incarnationId', 'writable', 'verdict'}.issubset(row)
            and is_processless_disconnected_terminal(row)
        )
        if is_proc_less:
            if ((wpath not in (None, '') and not wpath.startswith('/'))
                    or (cwd not in (None, '') and not cwd.startswith('/'))):
                raise ReadError('Orca terminal list contains a malformed local terminal path.')
        else:
            if ((wpath is not None and not wpath.startswith('/'))
                    or (cwd is not None and not cwd.startswith('/'))):
                raise ReadError('Orca terminal list contains a malformed local terminal path.')
            if not connected and not row.get('ptyId') and not row.get('incarnationId'):
                raise ReadError('Orca terminal list contains a contradictory disconnected terminal row.')
        local.append(row)
        if tab_id:
            by_tab.setdefault(tab_id, []).append(row)
    return local, by_tab


def _check_in_use(dest: pathlib.Path, runner: Runner, *, allow_ended_tabs: bool,
                  presentation: list[dict[str, Any]], budget: _Budget | None = None) -> tuple[list[str], str | None]:
    from om_admin_fam_pod import is_processless_disconnected_terminal

    terms = runner.orca_terminals(budget=budget)
    local, by_tab = _validate_orca_terminals(terms)
    cwd_map = _validate_cwd_map({'terminals': runner.read_terminal_cwds()})

    def _wt_match(r: dict[str, Any]) -> bool:
        return isinstance(r.get('worktreePath'), str) and wt._path_matches(r['worktreePath'], dest)

    def _cwd_match(r: dict[str, Any]) -> bool:
        return isinstance(r.get('cwd'), str) and wt._path_matches(r['cwd'], dest)

    def _live_proc_cwd_match(r: dict[str, Any]) -> bool:
        return any(wt._path_matches(p['cwd'], dest) for p in cwd_map.get(r['handle'], ()))

    def _ended(r: dict[str, Any]) -> bool:
        if r.get('connected') is True:
            return False
        if ({'ptyId', 'incarnationId', 'writable', 'verdict'}.issubset(r)
                and is_processless_disconnected_terminal(r)):
            return not cwd_map.get(r['handle'])
        if r.get('verdict') != 'exited':
            return False
        pane = f"{r['tabId']}:{r['leafId']}" if (r.get('tabId') and r.get('leafId')) else None
        return not [p for p in cwd_map.get(r['handle'], ()) if pane is None or p.get('pane') == pane]

    close_handles: list[str] = []
    seen_tab_ids: set[str] = set()
    skip_handles: set[str] = set()

    for row in local:
        in_wt = _wt_match(row)
        in_cwd = _cwd_match(row)
        in_live_cwd = _live_proc_cwd_match(row)
        if not in_wt and not in_cwd and not in_live_cwd:
            continue
        if in_live_cwd:
            return [], f"live Orca terminal {row['handle']} (process cwd in folder)"
        if not allow_ended_tabs:
            return [], f"remaining Orca terminal {row['handle']}"
        if not in_wt:
            return [], f"foreign Orca terminal {row['handle']} (cwd in folder)"
        if not _ended(row):
            return [], f"live Orca terminal {row['handle']}"
        if not _is_verified_coordinator_terminal(row, dest, presentation):
            return [], f"unverified non-coordinator Orca terminal {row['handle']}"
        tab_id = row.get('tabId')
        if isinstance(tab_id, str) and tab_id:
            siblings = by_tab.get(tab_id, ())
            for sib in siblings:
                if (not _wt_match(sib) or not _ended(sib)
                        or not _is_verified_coordinator_terminal(sib, dest, presentation)):
                    return [], f'shared Orca tab {tab_id} has another live, foreign or non-coordinator pane'
            skip_handles.add(row['handle'])
            if tab_id not in seen_tab_ids:
                seen_tab_ids.add(tab_id)
                close_handles.append(row['handle'])
        else:
            skip_handles.add(row['handle'])
            close_handles.append(row['handle'])

    # Validate agents + remaining terminals via wt.assert_not_in_use (after validating full inventory above).
    orig_rows = terms['terminals']
    kept_rows = [r for r in orig_rows if r.get('handle') not in (skip_handles if allow_ended_tabs else set())]
    view = dict(terms, terminals=kept_rows, totalCount=len(kept_rows))
    if isinstance(view.get('page'), dict):
        view['page'] = dict(view['page'])
        for k in ('total', 'totalCount'):
            if k in view['page']:
                view['page'][k] = len(kept_rows)
    try:
        wt.assert_not_in_use(dest, pod_runner=lambda env=None: runner.pod_all(env, budget=budget),
                             orca_runner=lambda: view, cwd_runner=lambda: cwd_map,
                             agent_runner=lambda: runner.orca_agents(budget=budget))
    except ValueError as exc:
        msg = str(exc)
        if ' is still in use by ' in msg:
            return [], msg.split(' is still in use by ', 1)[1].split('. ', 1)[0]
        raise ReadError(msg) from None

    proc_info = runner.read_folder_procs(dest)
    if isinstance(proc_info, list):
        pids, socket_held = proc_info, False
    elif isinstance(proc_info, dict):
        pids = proc_info.get('pids')
        socket_held = proc_info.get('socket_held', False)
        if not isinstance(pids, list) or type(socket_held) is not bool:
            raise ReadError('Folder processes returned malformed data.')
    else:
        raise ReadError('Folder processes returned malformed data.')
    if pids:
        return [], f'live process in folder (pid {pids[0]})'
    if socket_held:
        return [], 'live Unix socket in folder'
    return close_handles, None


def _ensure_target_commit_local(root: pathlib.Path, target: str, target_oid: str, runner: Runner,
                                *, budget: _Budget | None = None) -> None:
    obj_type = _batch_object_type(root, target_oid, runner, budget=budget)
    if obj_type == 'commit':
        return
    if obj_type != 'missing':
        raise ReadError(f'Target OID {target_oid} is not a commit ({obj_type}).')
    # Fetch objects only: never write FETCH_HEAD and never overwrite tracking refs.
    rc_f, _, err_f = runner.git(
        root, 'fetch', '--no-write-fetch-head', '--quiet', '--no-tags', 'origin',
        f'refs/heads/{target}', timeout=45.0, budget=budget,
    )
    if rc_f != 0:
        raise ReadError(f'git fetch origin {target} failed: {err_f.strip()[:120]}')
    if _batch_object_type(root, target_oid, runner, budget=budget) != 'commit':
        raise ReadError(f'Live target commit {target_oid} missing after fetch.')


def _repo_snapshot(repo: str, root: pathlib.Path, runner: Runner, *,
                   budget: _Budget | None = None) -> dict[str, Any]:
    if budget is not None:
        budget.check_time()
    roles = runner.read_roles(repo)
    presentation = runner.read_presentation(repo)
    gh_host, slug = _verify_origin_identity(root, runner, budget=budget)

    # Read live default branch and exact live HEAD OID from origin.
    rc_sym, sym_out, err_sym = runner.git(root, 'ls-remote', '--symref', 'origin', 'HEAD',
                                          timeout=45.0, budget=budget)
    if rc_sym != 0:
        raise ReadError(f'git ls-remote --symref origin HEAD failed: {(err_sym or sym_out).strip()[:120]}')
    target: str | None = None
    live_head_oid: str | None = None
    for line in sym_out.splitlines():
        if not line.strip():
            continue
        left, sep, right = line.partition('\t')
        if not sep or right != 'HEAD':
            continue
        if left.startswith('ref: refs/heads/'):
            target = left.removeprefix('ref: refs/heads/')
        elif OID_RE.fullmatch(left):
            live_head_oid = left
    if not target or not live_head_oid:
        raise ReadError(f'Cannot read live default branch and HEAD OID for {root}.')

    rc3, ls_out, err3 = runner.git(root, 'ls-remote', 'origin', 'refs/heads/*', 'refs/pull/*/head',
                                   timeout=45.0, budget=budget)
    if rc3 != 0:
        raise ReadError(f'git ls-remote failed: {(err3 or ls_out).strip()[:120]}')
    remote_heads: dict[str, str] = {}
    pr_by_sha: dict[str, list[int]] = {}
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

    if remote_heads.get(target) != live_head_oid:
        raise ReadError(f'Live remote default branch {target} missing or moved during read.')

    _ensure_target_commit_local(root, target, live_head_oid, runner, budget=budget)

    pr_rows = runner.github(f'repos/{slug}/pulls?state=open&per_page=100',
                            paginate=True, hostname=gh_host, budget=budget)
    if not isinstance(pr_rows, list):
        raise ReadError('Open PR list is malformed.')
    open_heads: dict[str, int] = {}
    open_bases: dict[str, int] = {}
    for pr in pr_rows:
        if (not isinstance(pr, dict) or type(pr.get('number')) is not int or pr.get('state') != 'open'
                or not isinstance(pr.get('head'), dict) or not isinstance(pr.get('base'), dict)
                or not isinstance(pr['head'].get('ref'), str) or not isinstance(pr['base'].get('ref'), str)):
            raise ReadError('Open PR entry is malformed.')
        open_heads[pr['head']['ref']] = pr['number']
        open_bases[pr['base']['ref']] = pr['number']

    rc4, porc, err4 = runner.git(root, 'worktree', 'list', '--porcelain', budget=budget)
    if rc4 != 0 or err4.strip():
        raise ReadError(f'git worktree list failed: {(err4 or porc).strip()[:120]}')
    wt_rows = _parse_worktree_porcelain(porc)
    by_branch: dict[str, list[str]] = {}
    for row in wt_rows:
        if (br := str(row.get('branch', '')).removeprefix('refs/heads/')) and row.get('worktree'):
            by_branch.setdefault(br, []).append(str(row['worktree']))

    local_branches, symref_branches = _read_local_refs(root, runner, budget=budget)
    pod_rows = _read_pod(runner, budget=budget)

    protected_branches: set[str] = {target, 'main', 'master'}
    protected_branches.update(roles['branches'].keys())
    protected_branches.update(_in_progress_git_branches(root, wt_rows))
    for pr_row in pod_rows:
        if _pod_repo_matches(pr_row.repository, slug) and pr_row.target:
            protected_branches.add(pr_row.target)

    return {
        'roles': roles, 'presentation': presentation, 'gh_host': gh_host, 'slug': slug,
        'target': target, 'target_oid': live_head_oid, 'remote_heads': remote_heads,
        'pr_by_sha': pr_by_sha, 'open_heads': open_heads, 'open_bases': open_bases,
        'pod_rows': pod_rows, 'wt_rows': wt_rows, 'by_branch': by_branch,
        'local_branches': local_branches, 'symref_branches': symref_branches,
        'protected_branches': protected_branches, 'cache': {},
    }


def _issue_wait_blocker(gh_host: str, slug: str, branch: str | None, pr_num: int | None,
                        runner: Runner, cache: dict, *, budget: _Budget | None = None) -> str | None:
    from om_priority import WAIT_LINE

    def _matches(text: str) -> bool:
        for _, line in WAIT_LINE.findall(text or ''):
            if branch and re.search(rf'(?<![A-Za-z0-9._/-]){re.escape(branch)}(?![A-Za-z0-9._/-])', line):
                return True
            if pr_num is not None:
                if re.search(rf'(?<!\w)#{pr_num}(?!\d)', line):
                    return True
                if re.search(rf'(?i)(?<![A-Za-z0-9._/-]){re.escape(slug)}#{pr_num}(?!\d)', line):
                    return True
                if re.search(rf'(?i)https?://{re.escape(gh_host)}/{re.escape(slug)}/pull/{pr_num}(?!\d)', line):
                    return True
        return False

    if 'issues' not in cache:
        raw = runner.github(f'repos/{slug}/issues?state=open&per_page=100',
                            paginate=True, hostname=gh_host, budget=budget)
        if not isinstance(raw, list):
            raise ReadError('Open issue list is malformed.')
        issues: list[dict[str, Any]] = []
        for entry in raw:
            if not isinstance(entry, dict):
                raise ReadError('Open issue list contains a non-object entry.')
            if 'pull_request' in entry:
                continue
            if (type(entry.get('number')) is not int
                    or 'body' not in entry or (entry['body'] is not None and not isinstance(entry['body'], str))
                    or 'labels' not in entry or not isinstance(entry['labels'], list)
                    or any(not isinstance(lb, dict) or not isinstance(lb.get('name'), str) for lb in entry['labels'])):
                raise ReadError('Open issue entry is malformed.')
            if 'comments' in entry and (type(entry['comments']) is not int or entry['comments'] < 0):
                raise ReadError('Open issue comments count is malformed.')
            issues.append(entry)
        cache['issues'] = issues

    for issue in cache['issues']:
        num = issue['number']
        body = issue['body'] or ''
        if _matches(body):
            return f'open issue #{num} wait names this branch'
        # Fetch comments for EVERY open issue that may have comments (never skip unlabeled issues).
        comment_count = issue.get('comments')
        need_comments = comment_count is None or comment_count > 0
        if need_comments:
            if num not in cache.setdefault('comments', {}):
                cms = runner.github(f'repos/{slug}/issues/{num}/comments?per_page=100',
                                    paginate=True, hostname=gh_host, budget=budget)
                if (not isinstance(cms, list)
                        or any(not isinstance(cm, dict) or 'body' not in cm
                               or (cm['body'] is not None and not isinstance(cm['body'], str))
                               for cm in cms)):
                    raise ReadError(f'Comments for issue #{num} are malformed.')
                cache['comments'][num] = cms
            if any(_matches(cm['body'] or '') for cm in cache['comments'][num]):
                return f'open issue #{num} wait names this branch'
    return None


def _prove_safe(root: pathlib.Path, snap: dict, branch: str | None, tip_sha: str, runner: Runner,
                *, remote_only: bool = False, budget: _Budget | None = None) -> tuple[str | None, str | None]:
    if not OID_RE.fullmatch(tip_sha):
        raise ReadError(f'Invalid commit OID: {tip_sha!r}')
    if branch and branch in snap['open_heads']:
        return None, f"open PR #{snap['open_heads'][branch]} uses branch as head"
    if branch and branch in snap['open_bases']:
        return None, f"open PR #{snap['open_bases'][branch]} uses branch as base"

    target_oid = snap['target_oid']
    if remote_only:
        obj_type = _batch_object_type(root, tip_sha, runner, budget=budget)
        if obj_type == 'commit':
            has_local = True
        elif obj_type == 'missing':
            has_local = False
        else:
            raise ReadError(f'Remote tip {tip_sha} is not a commit ({obj_type}).')
    else:
        has_local = True

    if has_local:
        rc, _, err = runner.git(root, 'merge-base', '--is-ancestor', tip_sha, target_oid, budget=budget)
        if rc == 0:
            return 'direct', None
        if rc != 1:
            raise ReadError(f'git merge-base failed: {err.strip()[:120]}')
        rc_t, ttree, err_t = runner.git(root, 'rev-parse', '--verify', f'{target_oid}^{{tree}}', budget=budget)
        ttree = ttree.strip()
        if rc_t != 0 or not OID_RE.fullmatch(ttree):
            raise ReadError(f'Cannot resolve target tree {target_oid}: {err_t.strip()[:120]}')
        rc_m, mt, err_m = runner.git(root, 'merge-tree', '--write-tree', target_oid, tip_sha, budget=budget)
        mt_lines = mt.splitlines()
        if rc_m == 0:
            if err_m.strip() or not mt_lines or not OID_RE.fullmatch(mt_lines[0].strip()):
                raise ReadError(f'Malformed git merge-tree output: {(err_m or mt).strip()[:120]}')
            if mt_lines[0].strip() == ttree:
                return 'squashed-tree', None
        elif rc_m == 1:
            if not mt_lines or not OID_RE.fullmatch(mt_lines[0].strip()):
                raise ReadError(f'Malformed git merge-tree conflict output: {(err_m or mt).strip()[:120]}')
        else:
            raise ReadError(f'git merge-tree failed: {(err_m or mt).strip()[:120]}')

    # Check ALL matching PRs for this commit SHA before allowing any one to authorize deletion.
    pr_cache = snap['cache'].setdefault('prs', {})
    matching_merged: list[int] = []
    matching_closed: list[int] = []
    for pr_num in sorted(set(snap['pr_by_sha'].get(tip_sha, ()))) :
        if pr_num not in pr_cache:
            pr = runner.github(f"repos/{snap['slug']}/pulls/{pr_num}",
                               paginate=False, hostname=snap['gh_host'], budget=budget)
            if (not isinstance(pr, dict) or pr.get('number') != pr_num or pr.get('state') not in ('open', 'closed')
                    or not isinstance(pr.get('head'), dict) or not isinstance(pr['head'].get('sha'), str)
                    or not OID_RE.fullmatch(pr['head']['sha'])
                    or 'merged_at' not in pr
                    or (pr['merged_at'] is not None and (not isinstance(pr['merged_at'], str) or not pr['merged_at']))):
                raise ReadError(f'Pull request #{pr_num} response is malformed.')
            pr_cache[pr_num] = pr
        pr = pr_cache[pr_num]
        if pr['head']['sha'] != tip_sha:
            continue
        if pr['state'] == 'open':
            return None, f'open PR #{pr_num} uses commit'
        if isinstance(pr['merged_at'], str):
            matching_merged.append(pr_num)
        else:
            matching_closed.append(pr_num)

    if matching_merged:
        return f'merged-pr#{matching_merged[0]}', None
    if matching_closed:
        for pr_num in matching_closed:
            if block := (_pod_blocks(snap['pod_rows'], snap['slug'], None, branch, pr_num=pr_num)
                         or _issue_wait_blocker(snap['gh_host'], snap['slug'], branch, pr_num,
                                                runner, snap['cache'], budget=budget)):
                return None, block
        return f'closed-pr#{matching_closed[0]}', None
    return None, f"unmerged commit {tip_sha[:12]} not on {snap['target']} or closed PR"


def _check_worktree(repo: str, root: pathlib.Path, dest: pathlib.Path, branch: str | None, expected_sha: str,
                    runner: Runner, *, snap: dict | None, allow_ended_tabs: bool,
                    budget: _Budget | None = None) -> tuple[str | None, list[str], str | None]:
    s = _repo_snapshot(repo, root, runner, budget=budget) if snap is None else snap
    if _excluded_worktree(repo, root, dest, branch, s['roles'], s['protected_branches']):
        return None, [], 'excluded role, target or Analysts folder'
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
    # Slow proof first, then local checks so local state is as fresh as possible.
    proof, safe_reason = _prove_safe(root, s, branch, expected_sha, runner, budget=budget)
    if safe_reason or not proof:
        return None, [], safe_reason or 'unproved commit'
    if reason := (check_git_locks(root, dest, wt_row, branch)
                  or check_cleanliness(dest, runner, budget=budget)
                  or _pod_blocks(s['pod_rows'], s['slug'], dest, branch)):
        return None, [], reason
    ended_tabs, holder = _check_in_use(dest, runner, allow_ended_tabs=allow_ended_tabs,
                                       presentation=s['presentation'], budget=budget)
    if holder:
        return None, [], holder
    return proof, ended_tabs, None


def _revalidate_worktree_at_boundary(repo: str, root: pathlib.Path, dest: pathlib.Path, branch: str | None,
                                     expected_sha: str, expected_id: tuple[int, int], snap: dict,
                                     runner: Runner, *, budget: _Budget | None = None) -> str | None:
    """Fast strictly local revalidation executed while holding Pod's per-checkout lock."""
    if budget is not None:
        budget.check_time()
    try:
        st = dest.lstat()
    except OSError:
        return 'worktree missing before removal'
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return 'worktree replaced with symlink or non-directory'
    if (st.st_dev, st.st_ino) != expected_id:
        return 'worktree directory identity changed before removal'
    if _excluded_worktree(repo, root, dest, branch, snap['roles'], snap['protected_branches']):
        return 'excluded role, target or Analysts folder'
    if os.geteuid() != 0 and runner.assert_not_role is not None:
        try:
            runner.assert_not_role(repo, dest)
        except ValueError as exc:
            if str(exc).startswith('kept: '):
                return str(exc)
            raise ReadError(str(exc)) from None
    rc_w, porc, err_w = runner.git(root, 'worktree', 'list', '--porcelain', budget=budget)
    if rc_w != 0 or err_w.strip():
        raise ReadError(f'git worktree list failed at boundary: {(err_w or porc).strip()[:120]}')
    wt_rows = _parse_worktree_porcelain(porc)
    wt_row = next((r for r in wt_rows if r.get('worktree') == str(dest)), None)
    if wt_row is None:
        return 'worktree no longer registered'
    if (cur_sha := str(wt_row.get('HEAD', ''))) != expected_sha:
        return f'new commit appeared ({cur_sha[:12]} != {expected_sha[:12]})'
    if (cur_br := str(wt_row.get('branch', '')).removeprefix('refs/heads/') or None) != branch:
        return f'branch changed ({cur_br or "detached"})'
    if reason := (check_git_locks(root, dest, wt_row, branch)
                  or check_cleanliness(dest, runner, budget=budget)):
        return reason
    fresh_pod = _read_pod(runner, budget=budget)
    if pod_reason := _pod_blocks(fresh_pod, snap['slug'], dest, branch):
        return pod_reason
    _, holder = _check_in_use(dest, runner, allow_ended_tabs=False,
                              presentation=snap['presentation'], budget=budget)
    return holder


def _check_branch(repo: str, root: pathlib.Path, branch: str, expected_sha: str, runner: Runner,
                  *, snap: dict | None, remote: bool, budget: _Budget | None = None) -> tuple[str | None, str | None, dict]:
    s = _repo_snapshot(repo, root, runner, budget=budget) if snap is None else snap
    if _excluded_branch(branch, s['protected_branches']):
        return None, 'excluded role or target branch', s
    if not remote and branch in s['symref_branches']:
        return None, f"symbolic branch alias ({s['symref_branches'][branch]})", s
    _explicit_branch(root, branch, runner, budget=budget)
    if not remote:
        if s['by_branch'].get(branch):
            return None, 'branch is checked out in another folder', s
        if lock_reason := check_git_locks(root, None, None, branch):
            return None, lock_reason, s
        if (cur := s['local_branches'].get(branch)) != expected_sha:
            return None, f'branch moved ({(cur or "absent")[:12]} != {expected_sha[:12]})', s
    else:
        if s['by_branch'].get(branch):
            return None, 'branch is checked out in a local folder', s
        if branch in s['local_branches'] or branch in s['symref_branches']:
            return None, 'local branch exists', s
        if lock_reason := check_git_locks(root, None, None, branch):
            return None, lock_reason, s
        if (cur_rem := s['remote_heads'].get(branch)) is None:
            return None, None, s
        if cur_rem != expected_sha:
            return None, f'remote commit differs ({cur_rem[:12]} != {expected_sha[:12]})', s
    if pod_reason := _pod_blocks(s['pod_rows'], s['slug'], None, branch):
        return None, pod_reason, s
    proof, reason = _prove_safe(root, s, branch, expected_sha, runner, remote_only=remote, budget=budget)
    return proof, reason, s


def _recheck_branch_local_boundary(root: pathlib.Path, branch: str, expected_sha: str, snap: dict,
                                   runner: Runner, *, remote: bool, budget: _Budget | None = None) -> str | None:
    """Fast local recheck executed immediately after slow proofs and before ref deletion."""
    if budget is not None:
        budget.check_time()
    rc_w, porc, err_w = runner.git(root, 'worktree', 'list', '--porcelain', budget=budget)
    if rc_w != 0 or err_w.strip():
        raise ReadError(f'git worktree list failed before branch delete: {(err_w or porc).strip()[:120]}')
    wt_rows = _parse_worktree_porcelain(porc)
    for row in wt_rows:
        if str(row.get('branch', '')).removeprefix('refs/heads/') == branch:
            return 'branch checked out in a folder before delete'
    if branch in _in_progress_git_branches(root, wt_rows):
        return 'branch in use by an active Git operation'
    if lock_reason := check_git_locks(root, None, None, branch):
        return lock_reason
    local_branches, symref_branches = _read_local_refs(root, runner, budget=budget)
    if not remote:
        if branch in symref_branches:
            return f'symbolic branch alias ({symref_branches[branch]})'
        if local_branches.get(branch) != expected_sha:
            return 'branch moved before delete'
        rc_sr, _, err_sr = runner.git(root, 'symbolic-ref', '-q', f'refs/heads/{branch}', budget=budget)
        if rc_sr == 0:
            return 'symbolic branch alias'
        if rc_sr != 1:
            raise ReadError(f'git symbolic-ref check failed for {branch}: {err_sr.strip()[:120]}')
    else:
        if branch in local_branches or branch in symref_branches:
            return 'local branch reappeared before remote delete'
        gh_host, slug = _verify_origin_identity(root, runner, budget=budget)
        if (gh_host, slug.lower()) != (snap['gh_host'], snap['slug'].lower()):
            raise ReadError('Origin remote identity changed before push.')
    fresh_pod = _read_pod(runner, budget=budget)
    return _pod_blocks(fresh_pod, snap['slug'], None, branch)


def _emit_log(report: dict[str, Any], line: str, on_log: Callable[[str], None] | None) -> None:
    report['logs'].append(line)
    if on_log is not None:
        on_log(line)


def _delete_remote(repo: str, root: pathlib.Path, branch: str, tip_sha: str, runner: Runner,
                   report: dict[str, Any], *, budget: _Budget | None = None,
                   on_log: Callable[[str], None] | None = None) -> bool:
    p4, r4, snap = _check_branch(repo, root, branch, tip_sha, runner, snap=None, remote=True, budget=budget)
    if r4:
        report['kept'].append({'item': f'remote-branch:{branch}', 'reason': r4})
        return False
    if not p4:
        return False
    if b_reason := _recheck_branch_local_boundary(root, branch, tip_sha, snap, runner, remote=True, budget=budget):
        report['kept'].append({'item': f'remote-branch:{branch}', 'reason': b_reason})
        return False
    rc, out, err = runner.git(root, 'push', 'origin', f'--force-with-lease=refs/heads/{branch}:{tip_sha}',
                              '--', f':refs/heads/{branch}', timeout=45.0, budget=budget)
    if rc != 0:
        raise ValueError(f'git push delete failed for {branch}: {(err or out).strip()[:120]}')
    report['removed'].append({'kind': 'github-branch', 'name': branch, 'commit': tip_sha, 'proof': p4})
    _emit_log(report, f'removed github-branch {repo} {branch} commit={tip_sha[:12]} ({tip_sha}) [{p4}]', on_log)
    return True


def _delete_branch_pair(repo: str, root: pathlib.Path, branch: str, tip_sha: str, runner: Runner,
                        report: dict[str, Any], *, budget: _Budget | None = None,
                        on_log: Callable[[str], None] | None = None,
                        allow_remote: bool = True) -> bool:
    p3, r3, snap = _check_branch(repo, root, branch, tip_sha, runner, snap=None, remote=False, budget=budget)
    if r3 or not p3:
        report['kept'].append({'item': f'branch:{branch}', 'reason': r3 or 'branch changed before delete'})
        return False
    if b_reason := _recheck_branch_local_boundary(root, branch, tip_sha, snap, runner, remote=False, budget=budget):
        report['kept'].append({'item': f'branch:{branch}', 'reason': b_reason})
        return False
    rc, out, err = runner.git(root, 'update-ref', '--no-deref', '-d', f'refs/heads/{branch}', tip_sha, budget=budget)
    if rc != 0:
        raise ValueError(f'git update-ref -d failed for {branch}: {(err or out).strip()[:120]}')
    report['removed'].append({'kind': 'local-branch', 'name': branch, 'commit': tip_sha, 'proof': p3})
    _emit_log(report, f'removed local-branch {repo} {branch} commit={tip_sha[:12]} ({tip_sha}) [{p3}]', on_log)
    if allow_remote:
        _delete_remote(repo, root, branch, tip_sha, runner, report, budget=budget, on_log=on_log)
    return True


def _plan_from_preview(preview: dict[str, Any]) -> dict[str, set]:
    """Extract exact previewed (identity, SHA) pairs so manual apply never touches unpreviewed items."""
    folders: set[tuple[str, str]] = set()
    local_branches: set[tuple[str, str]] = set()
    github_branches: set[tuple[str, str]] = set()
    for row in preview.get('would_remove', ()):
        kind, name, commit = row['kind'], row['name'], row['commit']
        if kind == 'folder':
            folders.add((name, commit))
        elif kind == 'local-branch':
            local_branches.add((name, commit))
        elif kind == 'github-branch':
            github_branches.add((name, commit))
    return {'folders': folders, 'local_branches': local_branches, 'github_branches': github_branches}


def _process_repo(repo: str, *, apply: bool, runner: Runner, budget: _Budget,
                  allowed_plan: dict[str, set] | None = None,
                  on_log: Callable[[str], None] | None = None) -> dict[str, Any]:
    repo = wt.registered(repo)
    root, _ = wt.roots(repo)
    report: dict[str, Any] = {
        'project': repo, 'would_remove': [], 'removed': [], 'kept': [],
        'logs': [], 'errors': [], 'incomplete': False,
    }
    if not root.is_dir():
        return report

    # Phase 1: complete read-only look across the repository; any ReadError aborts with zero removals.
    wt_ready: list[tuple[pathlib.Path, str | None, str, str, list[str]]] = []
    br_ready: list[tuple[str, str, str, bool]] = []
    try:
        budget.check_time()
        snap = _repo_snapshot(repo, root, runner, budget=budget)
        handled_branches: set[str] = set()
        for row in snap['wt_rows']:
            budget.check_time()
            dest = pathlib.Path(row['worktree'])
            branch = str(row.get('branch', '')).removeprefix('refs/heads/') or None
            if _excluded_worktree(repo, root, dest, branch, snap['roles'], snap['protected_branches']):
                continue
            if branch:
                handled_branches.add(branch)
            tip_sha = str(row.get('HEAD', ''))
            if not OID_RE.fullmatch(tip_sha):
                raise ReadError(f'Worktree {dest.name} has unreadable HEAD.')
            proof, ended_tabs, reason = _check_worktree(
                repo, root, dest, branch, tip_sha, runner, snap=snap, allow_ended_tabs=True, budget=budget,
            )
            if reason or not proof:
                report['kept'].append({'item': f'worktree:{dest.name}', 'reason': reason or 'unproved commit'})
            else:
                wt_ready.append((dest, branch, tip_sha, proof, ended_tabs))
        for is_rem, src in ((False, snap['local_branches']), (True, snap['remote_heads'])):
            kind = 'remote-branch' if is_rem else 'branch'
            for branch, tip_sha in sorted(src.items()):
                budget.check_time()
                if (branch in handled_branches
                        or _excluded_branch(branch, snap['protected_branches'])
                        or not _is_task_branch(branch, tip_sha, snap['pr_by_sha'])
                        or (not is_rem and snap['by_branch'].get(branch))
                        or (is_rem and (branch in snap['local_branches'] or branch in snap['symref_branches'] or snap['by_branch'].get(branch)))):
                    continue
                proof, reason, _ = _check_branch(repo, root, branch, tip_sha, runner, snap=snap,
                                                 remote=is_rem, budget=budget)
                if reason or not proof:
                    report['kept'].append({'item': f'{kind}:{branch}', 'reason': reason or 'unproved commit'})
                else:
                    br_ready.append((branch, tip_sha, proof, is_rem))
    except _BudgetExceeded:
        report['incomplete'] = True
        return report
    except (ReadError, ValueError) as exc:
        report['kept'].clear()
        report['errors'].append(str(exc))
        report['incomplete'] = True
        return report

    if not apply:
        for dest, branch, tip_sha, proof, ended_tabs in wt_ready:
            for h in ended_tabs:
                report['would_remove'].append({'kind': 'tab', 'name': h, 'worktree': dest.name, 'commit': tip_sha, 'proof': proof})
            report['would_remove'].append({'kind': 'folder', 'name': dest.name, 'commit': tip_sha, 'proof': proof})
            if branch and not _excluded_branch(branch, snap['protected_branches']) and len(snap['by_branch'].get(branch, ())) <= 1:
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
    for dest, branch, tip_sha, _, ended_tabs in wt_ready:
        if allowed_plan is not None and (dest.name, tip_sha) not in allowed_plan['folders']:
            continue
        try:
            budget.check_time()
        except _BudgetExceeded:
            report['incomplete'] = True
            return report
        if not budget.folder_available():
            report['incomplete'] = True
            break
        item = f'worktree:{dest.name}'
        try:
            aborted = False
            for handle in ended_tabs:
                budget.check_time()
                p2, tabs2, r2 = _check_worktree(repo, root, dest, branch, tip_sha, runner,
                                                snap=None, allow_ended_tabs=True, budget=budget)
                if r2 or not p2 or handle not in tabs2:
                    report['kept'].append({'item': item, 'reason': r2 or 'tab state changed before close'})
                    aborted = True
                    break
                runner.close_tab(handle, budget=budget)
                report['removed'].append({'kind': 'tab', 'name': handle, 'commit': tip_sha, 'proof': p2})
                _emit_log(report, f'removed tab {repo} {dest.name} {handle} commit={tip_sha[:12]} ({tip_sha}) [{p2}]', on_log)
            if aborted:
                continue

            # Run slow proof BEFORE taking Pod's per-checkout lock.
            budget.check_time()
            fresh_snap = _repo_snapshot(repo, root, runner, budget=budget)
            proof2, safe_reason2 = _prove_safe(root, fresh_snap, branch, tip_sha, runner, budget=budget)
            if safe_reason2 or not proof2:
                report['kept'].append({'item': item, 'reason': safe_reason2 or 'commit proof changed before removal'})
                continue
            try:
                pre_st = dest.lstat()
            except OSError:
                report['kept'].append({'item': item, 'reason': 'worktree missing before removal'})
                continue
            if stat.S_ISLNK(pre_st.st_mode) or not stat.S_ISDIR(pre_st.st_mode):
                report['kept'].append({'item': item, 'reason': 'worktree missing or symlink'})
                continue
            expected_id = (pre_st.st_dev, pre_st.st_ino)

            # Hold Pod's per-checkout lock through final boundary validation AND worktree removal.
            try:
                with _hold_pod_checkout_locks(dest, runner, budget=budget):
                    b_reason = _revalidate_worktree_at_boundary(
                        repo, root, dest, branch, tip_sha, expected_id, fresh_snap, runner, budget=budget,
                    )
                    if b_reason:
                        report['kept'].append({'item': item, 'reason': b_reason})
                        continue
                    runner.remove_wt(root, dest, budget=budget)
            except CleanupBusy as busy:
                report['kept'].append({'item': item, 'reason': str(busy)})
                continue

            budget.folders_done += 1
            report['removed'].append({'kind': 'folder', 'name': dest.name, 'commit': tip_sha, 'proof': proof2})
            _emit_log(report, f'removed folder {repo} {dest.name} commit={tip_sha[:12]} ({tip_sha}) [{proof2}]', on_log)
            if branch and not _excluded_branch(branch, fresh_snap['protected_branches']):
                allow_loc = allowed_plan is None or (branch, tip_sha) in allowed_plan['local_branches']
                allow_rem = allowed_plan is None or (branch, tip_sha) in allowed_plan['github_branches']
                if allow_loc:
                    _delete_branch_pair(repo, root, branch, tip_sha, runner, report,
                                        budget=budget, on_log=on_log, allow_remote=allow_rem)
        except _BudgetExceeded:
            report['incomplete'] = True
            return report
        except (ReadError, ValueError) as exc:
            report['errors'].append(f'{item}: {exc}')
            report['incomplete'] = True
            return report

    for branch, tip_sha, _, is_rem in br_ready:
        if allowed_plan is not None:
            key_set = allowed_plan['github_branches'] if is_rem else allowed_plan['local_branches']
            if (branch, tip_sha) not in key_set:
                continue
        try:
            budget.check_time()
        except _BudgetExceeded:
            report['incomplete'] = True
            return report
        if not budget.branch_available():
            report['incomplete'] = True
            break
        try:
            if is_rem:
                if _delete_remote(repo, root, branch, tip_sha, runner, report, budget=budget, on_log=on_log):
                    budget.branches_done += 1
            else:
                allow_rem = allowed_plan is None or (branch, tip_sha) in allowed_plan['github_branches']
                if _delete_branch_pair(repo, root, branch, tip_sha, runner, report,
                                       budget=budget, on_log=on_log, allow_remote=allow_rem):
                    budget.branches_done += 1
        except _BudgetExceeded:
            report['incomplete'] = True
            return report
        except (ReadError, ValueError) as exc:
            report['errors'].append(f'branch:{branch}: {exc}')
            report['incomplete'] = True
            return report
    return report


def _error_project_report(repo: str, msg: str) -> dict[str, Any]:
    return {
        'project': repo, 'would_remove': [], 'removed': [], 'kept': [],
        'logs': [], 'errors': [msg], 'incomplete': True,
    }


def _prepare_runner(runner: Runner | None) -> Runner:
    active = Runner() if runner is None else runner
    if active.assert_not_role is None and os.geteuid() != 0:
        active = dataclasses.replace(active, assert_not_role=wt.assert_not_role)
    return active


def run_cleanup(*, projects: list[str] | None = None, apply: bool = False, runner: Runner | None = None,
                max_folders: int | None = None, max_branches: int | None = None,
                budget_seconds: float | None = None, lock_path: pathlib.Path | None = None,
                on_log: Callable[[str], None] | None = None) -> dict[str, Any]:
    active = _prepare_runner(runner)
    if apply:
        active.check_contract()
    repo_list = list(c.config()['repos']) if projects is None else list(projects)
    deadline = (active.clock() + budget_seconds) if budget_seconds is not None else None
    budget = _Budget(clock=active.clock, max_folders=max_folders, max_branches=max_branches, deadline=deadline)
    result: dict[str, Any] = {'mode': 'apply' if apply else 'preview', 'projects': {}}
    with cleanup_lock(lock_path, runner=active, budget=budget):
        for repo in repo_list:
            if budget.timed_out or (deadline is not None and active.clock() >= deadline):
                budget.timed_out = True
                result['projects'][repo] = {
                    'project': repo, 'would_remove': [], 'removed': [], 'kept': [],
                    'logs': [], 'errors': [], 'incomplete': True,
                }
                continue
            try:
                result['projects'][repo] = _process_repo(
                    repo, apply=apply, runner=active, budget=budget, on_log=on_log,
                )
            except (ReadError, ValueError, OSError) as exc:
                result['projects'][repo] = _error_project_report(repo, str(exc))
    return result


def run_manual_apply(project: str, *, runner: Runner | None = None,
                     lock_path: pathlib.Path | None = None,
                     budget_seconds: float = MANUAL_BUDGET_SECONDS,
                     on_preview: Callable[[dict[str, Any]], None] | None = None,
                     on_log: Callable[[str], None] | None = None) -> dict[str, Any]:
    """Single-lock manual preview-then-apply restricted strictly to previewed identities and SHAs."""
    active = _prepare_runner(runner)
    active.check_contract()
    repo = wt.registered(project)
    deadline = active.clock() + budget_seconds
    budget = _Budget(clock=active.clock, deadline=deadline)
    with cleanup_lock(lock_path, runner=active, budget=budget):
        try:
            preview_repo = _process_repo(repo, apply=False, runner=active, budget=budget)
        except (ReadError, ValueError, OSError) as exc:
            preview_repo = _error_project_report(repo, str(exc))
        plan_doc = {'mode': 'preview', 'projects': {repo: preview_repo}}
        if on_preview is not None:
            on_preview(plan_doc)
        if preview_repo['errors'] or preview_repo.get('incomplete'):
            err_list = list(preview_repo['errors']) or ['Preview incomplete; refusing apply.']
            return {
                'mode': 'apply',
                'plan': plan_doc,
                'projects': {repo: {
                    'project': repo, 'would_remove': [], 'removed': [],
                    'kept': list(preview_repo['kept']), 'logs': [],
                    'errors': err_list, 'incomplete': True,
                }},
            }
        allowed_plan = _plan_from_preview(preview_repo)
        try:
            applied_repo = _process_repo(
                repo, apply=True, runner=active, budget=budget,
                allowed_plan=allowed_plan, on_log=on_log,
            )
        except (ReadError, ValueError, OSError) as exc:
            applied_repo = _error_project_report(repo, str(exc))
        return {'mode': 'apply', 'plan': plan_doc, 'projects': {repo: applied_repo}}


def hourly_round(*, runner: Runner | None = None, settings_path: pathlib.Path | None = None,
                 round_path: pathlib.Path | None = None, lock_path: pathlib.Path | None = None,
                 now: float | None = None, preview_only: bool = False) -> dict[str, Any]:
    """Hourly pass: preview by default; [cleanup].enabled = true switches removal on."""
    do_apply = False if preview_only else cleanup_enabled(settings_path)
    report = run_cleanup(
        apply=do_apply, runner=runner, max_folders=HOURLY_MAX_FOLDERS,
        max_branches=HOURLY_MAX_BRANCHES, budget_seconds=HOURLY_BUDGET_SECONDS,
        lock_path=lock_path, on_log=lambda line: print(line, flush=True),
    )
    summary = {
        'at': time.time() if now is None else float(now),
        'mode': report['mode'],
        'projects': {
            r: {
                'kept': d['kept'],
                'errors': d['errors'],
                'incomplete': bool(d['errors'] or d.get('incomplete')),
            }
            for r, d in report['projects'].items()
        },
    }
    c.atomic(c.TASK_CLEANUP_ROUND if round_path is None else pathlib.Path(round_path),
             json.dumps(summary, sort_keys=True))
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
        prefix = f'task-cleanup:{project}:'
        err_prefix = f'task-cleanup:{project}:err:'
        dprefix = f'task-cleanup-dropped:{project}:'
        is_kept_key = lambda k: k.startswith(prefix) and not k.startswith(err_prefix)

        errors = [e for e in (pdata.get('errors') or ()) if isinstance(e, str) and e]
        incomplete = bool(pdata.get('incomplete') or errors)

        # Surface read/cleanup errors separately without erasing kept-item deduplication state.
        if errors:
            eh = hashlib.sha256('\n'.join(errors).encode()).hexdigest()[:16]
            err_key = f'{err_prefix}{eh}'
            for old in [k for k in watch['seen'] if k.startswith(err_prefix) and k != err_key]:
                save('seen', old)
            for old in [k for k in watch['rows'] if k.startswith(err_prefix) and k != err_key]:
                save('rows', old)
            run = lead_run_fn(project)
            if run and run not in quiet and err_key not in watch['rows'] and err_key not in watch['seen']:
                elines = [f'Finished-job cleanup ({mode}) hit error(s) in {project} (no removals past failure):',
                          *(f'- {e}' for e in errors[:10])]
                ref = hashlib.sha256(f'{err_key}:{run}:{int(at)}'.encode()).hexdigest()[:32]
                save('rows', err_key, dict(
                    letter(run, f'Finished-job cleanup error ({project})', '\n'.join(elines), ref=ref),
                    mark=err_key, task_cleanup_marks=[err_key],
                ))
        else:
            for old in [k for k in watch['seen'] if k.startswith(err_prefix)]:
                save('seen', old)
            for old in [k for k in watch['rows'] if k.startswith(err_prefix)]:
                save('rows', old)

        current: set[str] = set()
        current_drop: set[str] = set()
        pending: list[tuple[str, str, str]] = []
        for entry in pdata['kept']:
            if not isinstance(entry, dict) or not isinstance(entry.get('item'), str) or not isinstance(entry.get('reason'), str):
                continue
            item, reason = entry['item'], entry['reason']
            ih = hashlib.sha256(item.encode()).hexdigest()[:12]
            rh = hashlib.sha256(reason.encode()).hexdigest()[:12]
            mark, drop = f'{prefix}item:{ih}:{rh}', f'{dprefix}item:{ih}:{rh}'
            current.add(mark)
            current_drop.add(drop)
            if mark not in watch['seen'] and drop not in watch['seen']:
                pending.append((item, reason, mark))

        # Never prune kept-item marks or pending receipts on incomplete or errored rounds.
        if not incomplete:
            for old in [k for k in watch['seen'] if is_kept_key(k) and k not in current]:
                save('seen', old)
            for old in [k for k in watch['seen'] if k.startswith(dprefix) and k not in current_drop]:
                save('seen', old)
            if not pending:
                for old in [k for k in watch['rows'] if is_kept_key(k)]:
                    save('rows', old)
                continue
        elif not pending:
            continue

        run = lead_run_fn(project)
        if not run or run in quiet:
            continue
        pending.sort(key=lambda t: (t[0], t[1]))
        batch = pending[:40]
        marks = sorted(m for _, _, m in batch)
        row_key = f'{prefix}batch:' + hashlib.sha256('\n'.join(marks).encode()).hexdigest()[:16]
        if not incomplete:
            for old in [k for k in watch['rows'] if is_kept_key(k) and k != row_key]:
                save('rows', old)
        if row_key in watch['rows'] or row_key in watch['seen']:
            continue
        lines = [f'Finished-job cleanup ({mode}) kept {len(batch)} item(s) in {project}:',
                 *(f'- {item}: {reason}' for item, reason, _ in batch)]
        if len(pending) > len(batch):
            lines.append(f'... {len(pending) - len(batch)} more will follow in the next message.')
        ref = hashlib.sha256(f'{row_key}:{run}:{int(at)}'.encode()).hexdigest()[:32]
        save('rows', row_key, dict(
            letter(run, f'Finished-job cleanup kept items ({project})', '\n'.join(lines), ref=ref),
            mark=row_key, task_cleanup_marks=marks,
        ))


def _format_text(report: dict[str, Any], *, include_logs: bool = True) -> str:
    lines: list[str] = []
    for repo, pdata in report['projects'].items():
        lines.append(f'Finished-job cleanup ({report["mode"]}): {repo}')
        lines.extend(f"  would remove {r['kind']} {r['name']} commit={r['commit'][:12]} [{r['proof']}]" for r in pdata['would_remove'])
        if include_logs:
            lines.extend('  ' + line for line in pdata['logs'])
        lines.extend(f"  kept {r['item']}: {r['reason']}" for r in pdata['kept'])
        lines.extend(f'  error: {e}' for e in pdata['errors'])
        if not any(pdata[k] for k in ('would_remove', 'logs', 'kept', 'errors')):
            lines.append('  nothing to remove or keep.')
    return '\n'.join(lines)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    rest, applied = c.take_apply(args)
    ap = argparse.ArgumentParser(prog='omctl tasks clean', description=__doc__.splitlines()[0])
    ap.add_argument('project', nargs='?', help='Registered repository (required with apply)')
    ap.add_argument('--json', action='store_true', dest='as_json')
    parsed = ap.parse_args(rest)
    c.require_host(c.DEV_HOST, root=False)
    c.require_owner('omctl tasks clean')
    if applied and not parsed.project:
        raise ValueError('Manual apply requires a registered PROJECT; refusing to apply across all repositories.')
    if applied:
        report = run_manual_apply(
            parsed.project,
            on_preview=(None if parsed.as_json else lambda plan: print(_format_text(plan), flush=True)),
            on_log=(None if parsed.as_json else lambda line: print('  ' + line, flush=True)),
        )
        if parsed.as_json:
            print(json.dumps(report, sort_keys=True))
        else:
            print(_format_text(report, include_logs=False))
    else:
        projects = [wt.registered(parsed.project)] if parsed.project else None
        report = run_cleanup(projects=projects, apply=False, budget_seconds=MANUAL_BUDGET_SECONDS)
        print(json.dumps(report, sort_keys=True) if parsed.as_json else _format_text(report))
    return 1 if any(pdata['errors'] for pdata in report['projects'].values()) else 0


if __name__ == '__main__':
    try:
        _raw_args = sys.argv[1:]
        if len(_raw_args) == 3 and _raw_args[0] == '--internal-remove-worktree':
            _remove_worktree_direct(pathlib.Path(_raw_args[1]), pathlib.Path(_raw_args[2]))
            sys.exit(0)
        if len(_raw_args) == 2 and _raw_args[0] == '--internal-ensure-lock':
            _ensure_owner_lock_file(pathlib.Path(_raw_args[1]))
            sys.exit(0)
        sys.exit(main(_raw_args))
    except (CleanupBusy, ReadError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
