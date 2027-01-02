"""Finished-job manual cleanup CLI and removal core: close ended tab, remove folder, delete local branch (#438 part 2).

Only `omctl.handlers:tasks_clean` invokes `main`; hourly `om-root-hygiene` remains strictly read-only
until a later release after the preview week.
"""
from __future__ import annotations

import argparse, collections, contextlib, fcntl, json, os, pathlib, sqlite3, stat, subprocess, sys
from typing import Any

import om_core as c, om_pod_reads as pod_reads, om_task_cleanup as tc, om_worktree as wt

MAX_FOLDERS_PER_RUN = 5
KEEP_LIST_REL = '.local/state/om/task-cleanup-keep.txt'
KEEP_LIST_MAX_BYTES = 64 * 1024
_BAD_REF_CHARS = frozenset('~^:?*[\\')

class CleanupBusy(ValueError):
    """Another finished-job cleanup run already holds the lock."""

class _BranchDeleteError(ValueError):
    """Folder-local failure while deleting a local Git branch."""

def _valid_keep_path(entry: str) -> bool:
    return (entry.startswith('/') and len(entry) > 1 and not entry.endswith('/') and '//' not in entry
            and not any(ch <= ' ' or ch == '\x7f' or ch.isspace() for ch in entry)
            and not any(part in ('', '.', '..') for part in entry.split('/')[1:]))

def _valid_keep_branch(name: str) -> bool:
    if (not name or name == '@' or name[0] in ('-', '.', '/') or name[-1] in ('/', '.') or name.endswith('.lock')
            or '..' in name or '@{' in name or '//' in name
            or any(ch <= ' ' or ch == '\x7f' or ch.isspace() or ch in _BAD_REF_CHARS for ch in name)):
        return False
    return not any(not seg or seg.startswith('.') or seg.endswith('.lock') for seg in name.split('/'))

def read_keep_list(keep_path: pathlib.Path | None = None, *, require: bool = False) -> tuple[frozenset[str], frozenset[str], bool]:
    """Read optional owner-only keep list of exact folder paths and branch names; fail closed on any defect."""
    target = (c.HOME / KEEP_LIST_REL) if keep_path is None else pathlib.Path(keep_path)
    if not target.is_absolute() or any(p in ('', '.', '..') for p in target.parts[1:]):
        raise tc.ReadError('Unsafe keep list path.')
    uid = c.uidgid()[0] if os.geteuid() == 0 else os.geteuid()
    try: dfd = pod_reads._open_dir_no_follow(target.parent)
    except (pod_reads.Problem, OSError) as exc: raise tc.ReadError(f'Keep list directory unreadable or symlink: {exc}') from None
    if dfd is None:
        if require: raise tc.ReadError(f'Keep list missing; create {target} before running apply.')
        return frozenset(), frozenset(), False
    try:
        dst = os.fstat(dfd)
        if dst.st_uid not in (0, uid) or ((dst.st_mode & 0o002) and not (dst.st_mode & stat.S_ISVTX)):
            raise tc.ReadError('Unsafe or foreign-owned keep list directory.')
        fd = os.open(target.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dfd)
    except FileNotFoundError:
        if require: raise tc.ReadError(f'Keep list missing; create {target} before running apply.') from None
        return frozenset(), frozenset(), False
    except tc.ReadError: raise
    except OSError as exc: raise tc.ReadError(f'Keep list unreadable or symlink: {exc}') from None
    finally: os.close(dfd)
    try:
        with os.fdopen(fd, 'rb') as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != uid or (st.st_mode & 0o022):
                raise tc.ReadError('Keep list must be an owner-only regular file.')
            raw = f.read(KEEP_LIST_MAX_BYTES + 1)
    except tc.ReadError: raise
    except OSError as exc: raise tc.ReadError(f'Keep list unreadable: {exc}') from None
    if len(raw) > KEEP_LIST_MAX_BYTES: raise tc.ReadError('Keep list exceeds 64 KiB limit.')
    try: text = raw.decode('utf-8')
    except UnicodeDecodeError: raise tc.ReadError('Keep list is not valid UTF-8.') from None
    paths: set[str] = set()
    branches: set[str] = set()
    for lineno, raw_line in enumerate(text.split('\n'), 1):
        s = raw_line.removesuffix('\r')
        if not s.strip(' \t') or s.lstrip(' \t').startswith('#'): continue
        if s.startswith('/'):
            if _valid_keep_path(s): paths.add(s)
            else: raise tc.ReadError(f'Keep list line {lineno} invalid folder path: {s[:80]}')
        elif _valid_keep_branch(s): branches.add(s)
        else: raise tc.ReadError(f'Keep list line {lineno} invalid entry: {s[:80]}')
    return frozenset(paths), frozenset(branches), True

@contextlib.contextmanager
def cleanup_lock(lock_path: pathlib.Path | None = None):
    if os.geteuid() == 0:
        yield
        return
    target = (c.HOME / '.local/state/om/task-cleanup.lock') if lock_path is None else pathlib.Path(lock_path)
    if not target.is_absolute() or '..' in target.parts: raise tc.ReadError('Unsafe cleanup lock path.')
    uid, dfd, fd = os.geteuid(), -1, -1
    try:
        if (dfd := pod_reads._open_dir_no_follow(target.parent)) is None:
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            dfd = pod_reads._open_dir_no_follow(target.parent)
        if dfd is None or (dst := os.fstat(dfd)).st_uid not in (0, uid) or ((dst.st_mode & 0o002) and not (dst.st_mode & stat.S_ISVTX)): raise tc.ReadError('Unsafe or unreadable cleanup lock directory.')
        fd = os.open(target.name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, 0o600, dir_fd=dfd)
        os.close(dfd); dfd = -1
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != uid or (st.st_mode & 0o022): raise tc.ReadError('Unsafe cleanup lock file.')
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        for h in (dfd, fd):
            if h >= 0: os.close(h)
        raise CleanupBusy('Another finished-job cleanup run is already active.') from None
    except (pod_reads.Problem, OSError) as exc:
        for h in (dfd, fd):
            if h >= 0: os.close(h)
        raise tc.ReadError(f'Cannot open cleanup lock: {exc}') from None
    except BaseException:
        for h in (dfd, fd):
            if h >= 0: os.close(h)
        raise
    try: yield
    finally: os.close(fd)

def _repo_lock(root: pathlib.Path, branch: str) -> str | None:
    return next((r for r in ('packed-refs.lock', 'shallow.lock', 'config.lock', f'refs/heads/{branch}.lock') if (root / '.git' / r).exists()), None)
def _path_present(path: pathlib.Path) -> bool | None:
    try: path.lstat(); return True
    except FileNotFoundError: return False
    except OSError: return None
def _tab_keys(tabs: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    return sorted((t['handle'], t['tabId'], t['leafId'], t['worktreeId'], os.path.realpath(t['worktreePath']), t['runtimeId']) for t in tabs)
def _plan_tag(p: dict[str, Any]) -> str:
    return f"[pr#{p['pr']}]" if p['pr'] is not None else f"[target={p['target']}; GitHub branch kept]"
def _record_removal(rep: dict[str, Any], kind: str, name: str, line: str, sha: str, pr: int | None, on_log, *,
                    target: str | None = None, github_kept: bool = False) -> None:
    rep['removed'].append({
        'kind': kind, 'name': name, 'commit': sha,
        **({'pr': pr} if pr is not None else {}),
        **({'target': target} if target is not None else {}),
        **({'github_branch': 'kept'} if github_kept else {}),
    })
    rep['logs'].append(line)
    if on_log: on_log(line)

def _is_excluded(rn: str, root: pathlib.Path, dest: pathlib.Path, br: str | None, roles: dict[str, Any] | None = None,
                 keep: set[str] | frozenset[str] = frozenset(), keep_paths: frozenset[str] = frozenset(),
                 keep_branches: frozenset[str] = frozenset()) -> str | None:
    import om_coordinator_launch as launch
    if dest == root: return 'canonical checkout'
    if dest.parent != c.HOME / 'worktrees' / rn: return 'outside registered project worktrees'
    if dest == c.HOME / 'worktrees/os/director' or dest.name in ('lead', 'director', 'analysts'): return 'reserved role or analysts worktree'
    if why := launch.reserved_role_worktree_reason(dest, branch=br, worktrees_root=c.HOME / 'worktrees'): return why
    if roles is not None and str(dest) in roles['roles']: return 'reserved role worktree'
    if (str(dest) in keep_paths or (br is not None and br in keep_branches)
            or dest.name in keep or f'{rn}/{dest.name}' in keep or str(dest) in keep or (br is not None and br in keep)):
        return 'on keep list'
    return None

def _terminal_list() -> tuple[dict[str, Any], list[dict[str, Any]], str | None]:
    import om_admin_fam_pod as afp, om_orca_names as onames, om_start_ready as sr
    rep = tc._orca('terminal', 'list', '--environment', 'local', '--limit', str(onames.ORCA_SNAPSHOT_LIMIT))
    terms, runtime_id = rep.get('result'), afp._reply_runtime(rep)
    rows = terms.get('terminals') if isinstance(terms, dict) else None
    if (not isinstance(rows, list) or type(terms.get('totalCount')) is not int or terms.get('truncated') is not False
            or not sr._valid_inventory_paging(terms, rows) or not afp.complete_local_scope(terms.get('hostScope') or {})
            or any(not isinstance(r, dict) or not isinstance(r.get('handle'), str) or not r['handle'] for r in rows)
            or len({r['handle'] for r in rows}) != len(rows)):
        raise tc.ReadError('Orca terminal list is incomplete, malformed or has duplicate handles.')
    return terms, rows, runtime_id

def _close_tab(dest: pathlib.Path, tab: dict[str, Any], pres: list[dict[str, Any]]) -> str | None:
    import om_admin_fam_pod as afp, om_orca_status_prune as prune
    terms, rows, list_rt = _terminal_list()
    if list_rt != tab['runtimeId']: return 'Orca runtime changed before tab close'
    cwd_map = tc._state('terminal-cwds').get('terminals')
    if not isinstance(cwd_map, dict) or any(not isinstance(h, str) or not isinstance(ps, list) or any(not isinstance(i, dict) or not isinstance(i.get('cwd'), str) or not i['cwd'].startswith('/') for i in ps) for h, ps in cwd_map.items()):
        raise tc.ReadError('Orca terminal process cwds malformed.')
    try: saved = prune.owner_saved_panes()
    except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc: raise tc.ReadError(f'Orca saved layout unreadable: {exc}') from None
    tab_counts = collections.Counter(r['tabId'] for r in rows if isinstance(r.get('tabId'), str) and r['tabId'])
    row = next((r for r in rows if r['handle'] == tab['handle']), None)
    def _matches(r: Any) -> bool:
        return (isinstance(r, dict) and r.get('executionHostId') in (None, 'local') and r.get('handle') == tab['handle']
                and r.get('tabId') == tab['tabId'] and r.get('leafId') == tab['leafId'] and r.get('worktreeId') == tab['worktreeId']
                and tc._same_path(r.get('worktreePath'), dest) and not cwd_map.get(tab['handle'])
                and tc._is_ended_coordinator(r, dest, pres, cwd_map) and not prune.saved_single_pane(saved, terms, r))
    if not _matches(row) or tab_counts[tab['tabId']] != 1: return f"Orca tab {tab['tabId']} changed before close"
    show_rep = tc._orca('terminal', 'show', '--environment', 'local', '--terminal', tab['handle'])
    shown = (show_rep.get('result') or {}).get('terminal') if isinstance(show_rep.get('result'), dict) else None
    if afp._reply_runtime(show_rep) != tab['runtimeId'] or not _matches(shown): return f"Orca terminal show mismatch for tab {tab['tabId']}"
    close_rep = tc._orca('terminal', 'close', '--environment', 'local', '--terminal', tab['handle'], '--tab')
    close_d = (close_rep.get('result') or {}).get('close') if isinstance(close_rep.get('result'), dict) else None
    if (afp._reply_runtime(close_rep) != tab['runtimeId'] or not isinstance(close_d, dict)
            or close_d.get('handle') != tab['handle'] or close_d.get('ptyStopVerdict') is not None
            or close_d.get('closeMode') not in (None, 'tab')):
        raise tc.ReadError(f"Orca close reply did not confirm closing tab {tab['tabId']}.")
    _, after_rows, after_rt = _terminal_list()
    if after_rt != tab['runtimeId'] or any(r['handle'] == tab['handle'] or r.get('tabId') == tab['tabId'] for r in after_rows):
        raise tc.ReadError(f"Orca tab {tab['tabId']} still present after close.")
    return None

def _delete_local_branch(rn: str, root: pathlib.Path, br: str, sha: str, target_br: str, pr_num: int | None,
                         rep: dict[str, Any], on_log, *, keep: set[str] | frozenset[str] = frozenset(),
                         keep_path: pathlib.Path | None = None, require_keep_list: bool = False) -> None:
    _, keep_branches, _ = read_keep_list(keep_path, require=require_keep_list)
    wt_rows = tc._worktrees(root)
    snap = tc._snapshot(rn, root, wt_rows)
    slug_key = pod_reads.key(snap['slug']).lower()
    same_repo = lambda v: bool(v) and pod_reads.key(str(v)).lower() == slug_key
    keep_br = lambda reason: rep['kept'].append({'item': f'branch:{br}', 'reason': f'folder removed, local branch {br} kept: {reason}'})
    if br in keep_branches or br in keep: return keep_br('on keep list')
    if snap['alt_pod']: return keep_br('unclear: alternate Pod state home is configured')
    if snap['default_br'] is None: return keep_br('unclear: repository default branch could not be verified')
    if tc._protected_branch(br, snap['roles'], snap['default_br'], target_br) or (snap.get('integ_br') and br == snap['integ_br']): return keep_br(f'protected, default or target branch ({br})')
    if br in snap['open_h'] or br in snap['open_b']: return keep_br(f"open PR #{snap['open_h'].get(br) or snap['open_b'].get(br)} uses branch")
    blk = (next((r.objective for r in snap['open_pod'] if same_repo(r.repository) and (br in (r.branch, r.target) or (pr_num is not None and r.pr == pr_num))), None)
           or next((l.get('objective') for l in snap['pod_logs'] if l.get('state') == 'open' and same_repo(l.get('repository'))
                    and (br in (l.get('branch'), l.get('target')) or (pr_num is not None and pr_num in tc._log_prs(l)))), None))
    if blk: return keep_br(f'open Pod objective {blk} uses branch')
    if not br or br.startswith('-') or tc._git(root, 'check-ref-format', '--branch', br)[0] != 0: return keep_br('unsafe or invalid Git branch name')
    if any(str(r.get('branch', '')).removeprefix('refs/heads/') == br for r in wt_rows): return keep_br('local branch checked out in a worktree')
    if bad_r := _repo_lock(root, br): return keep_br(f'Git lock present ({bad_r})')
    if (rc_sym := tc._git(root, 'symbolic-ref', '-q', f'refs/heads/{br}')[0]) not in (0, 1): raise _BranchDeleteError(f'git symbolic-ref failed for {br}.')
    if rc_sym == 0: return keep_br('local branch is a symbolic ref')
    rc_v, out_v, err_v = tc._git(root, 'rev-parse', '--verify', f'refs/heads/{br}')
    if rc_v != 0 or err_v.strip() or out_v.strip() != sha: return keep_br('local branch changed or missing')
    rc_d, out_d, err_d = tc._git(root, 'update-ref', '--no-deref', '-d', f'refs/heads/{br}', sha)
    if rc_d != 0: raise _BranchDeleteError(f'git update-ref -d failed: {(err_d or out_d).strip()[:120]}')
    suffix = f' [target={target_br}; GitHub branch kept]' if pr_num is None else ''
    _record_removal(rep, 'local-branch', br, f'removed local-branch {rn} {br} commit={sha[:12]} ({sha}){suffix}',
                    sha, None, on_log, target=target_br if pr_num is None else None, github_kept=(pr_num is None))

def _refresh_plan(rn: str, root: pathlib.Path, p: dict[str, Any], keep: set[str] | frozenset[str],
                  keep_path: pathlib.Path | None, *, allow_tabs: set[str], match_tabs: bool,
                  require_keep_list: bool = False) -> tuple[dict[str, Any] | None, str | None, str | None]:
    dest = p['dest']
    keep_paths, keep_branches, _ = read_keep_list(keep_path, require=require_keep_list)
    wt_rows = tc._worktrees(root)
    snap = tc._snapshot(rn, root, wt_rows)
    if why := _is_excluded(rn, root, dest, p['branch'], snap['roles'], keep, keep_paths, keep_branches): return None, why, None
    rw = next((r for r in wt_rows if tc._same_path(r.get('worktree'), dest)), None)
    if rw is None or rw['HEAD'] != p['sha'] or str(rw.get('branch', '')).removeprefix('refs/heads/') != p['branch']: return None, 'changed since preview', None
    meta: dict[str, Any] = {}
    it, err = tc._evaluate(root, dest, rw, snap, allow_tabs=allow_tabs, expected_id=p['id'], meta=meta)
    if err: return None, it['reason'], err
    if (it['status'] != 'can_go' or meta.get('id') != p['id'] or it.get('pr') != p['pr']
            or meta.get('target') != p['target'] or (match_tabs and _tab_keys(meta.get('tabs', [])) != _tab_keys(p['tabs']))):
        return None, it['reason'] or 'changed since preview', None
    return snap, None, None

def _record_folder_error(dest: pathlib.Path, closed_tabs: list[str], exc: Exception, item: str, rep: dict[str, Any], outcome: str) -> str:
    present = _path_present(dest)
    disp = ('tab closed, folder kept (error)' if present is True else 'tab closed, folder state unknown after error') if closed_tabs else (
        'folder kept (error)' if present is True else 'folder state unknown after error')
    if present is True and closed_tabs: rep['kept'].append({'item': item, 'reason': f'{disp}: {exc}'})
    rep['errors'].append(f'{item}: {disp}: {exc}')
    return outcome

def _apply_one(rn: str, root: pathlib.Path, p: dict[str, Any], rep: dict[str, Any], keep: set[str] | frozenset[str],
               keep_path: pathlib.Path | None, on_log, *, require_keep_list: bool = False) -> str:
    dest, item, tag, no_pod = p['dest'], f"worktree:{p['dest'].name}", _plan_tag(p), (p['pr'] is None)
    s2, why, err = _refresh_plan(rn, root, p, keep, keep_path, allow_tabs={t['tabId'] for t in p['tabs']}, match_tabs=True, require_keep_list=require_keep_list)
    if err:
        rep['kept'].append({'item': item, 'reason': why or err}); rep['errors'].append(err); return 'system_error'
    if why or s2 is None:
        rep['kept'].append({'item': item, 'reason': why or 'changed since preview'}); return 'kept'
    closed_tabs: list[str] = []
    for tab in p['tabs']:
        if why := _close_tab(dest, tab, s2['pres']):
            rep['kept'].append({'item': item, 'reason': f'tab closed, folder kept: {why}' if closed_tabs else why}); return 'kept'
        closed_tabs.append(tab['handle'])
        _record_removal(rep, 'tab', tab['handle'], f"removed tab {rn} {dest.name} {tab['handle']} commit={p['sha'][:12]} ({p['sha']}) {tag}",
                        p['sha'], p['pr'], on_log, target=p['target'] if no_pod else None, github_kept=no_pod)
    if closed_tabs:
        s3, why3, err3 = _refresh_plan(rn, root, p, keep, keep_path, allow_tabs=set(), match_tabs=False, require_keep_list=require_keep_list)
        if err3:
            rep['kept'].append({'item': item, 'reason': f'tab closed, folder kept: {why3 or err3}'}); rep['errors'].append(err3); return 'system_error'
        if why3 or s3 is None:
            rep['kept'].append({'item': item, 'reason': f"tab closed, folder kept: {why3 or 'changed after tab close'}"}); return 'kept'
        s2 = s3
    def _final() -> None:
        kp, kb, _ = read_keep_list(keep_path, require=require_keep_list)
        fresh_roles, fresh_pres = tc._state('role-reservations', rn), tc._state('presentation', rn).get('records')
        if not isinstance(fresh_roles.get('roles'), dict) or not isinstance(fresh_roles.get('branches'), dict) or not isinstance(fresh_pres, list): raise tc.ReadError('Role or presentation state malformed.')
        if why_ex := _is_excluded(rn, root, dest, p['branch'], fresh_roles, keep, kp, kb): raise ValueError('kept: ' + why_ex)
        if tc._protected_branch(p['branch'], fresh_roles, s2['default_br'], p['target']): raise ValueError(f"kept: protected or default branch ({p['branch']})")
        if still_orca := tc._inspect_orca(dest, fresh_pres, allow_tabs=set()): raise ValueError('kept: ' + still_orca)
        if why_local := tc._local_check(root, dest, p['sha'], p['branch'], expected_id=p['id']): raise ValueError('kept: ' + why_local)
        if no_pod:
            s_np, why_np, err_np = _refresh_plan(rn, root, p, keep, keep_path, allow_tabs=set(), match_tabs=False, require_keep_list=require_keep_list)
            if err_np: raise tc.ReadError(err_np)
            if why_np or s_np is None: raise ValueError('kept: ' + (why_np or 'changed before removal'))
    try:
        _final()
        prev_opt = os.environ.get('GIT_OPTIONAL_LOCKS')
        os.environ['GIT_OPTIONAL_LOCKS'] = '0'
        try:
            if (cmd := wt.plan('remove', rn, dest.name)) is None: raise tc.ReadError('folder missing before removal')
            wt._apply_worktree(cmd, rn, dest.name, None, None, final_check=_final, quiet=True)
        finally:
            if prev_opt is None: os.environ.pop('GIT_OPTIONAL_LOCKS', None)
            else: os.environ['GIT_OPTIONAL_LOCKS'] = prev_opt
    except ValueError as exc:
        msg = str(exc)
        kept_r = None if isinstance(exc, tc.ReadError) else (
            msg[6:] if msg.startswith('kept: ')
            else (msg.split(' is still in use by ', 1)[1].split('. ', 1)[0] if ' is still in use by ' in msg and ' Also: ' not in msg
                  else (msg if any(t in msg for t in ('holds the checkout lock', 'Dirty/uninspectable', ' is locked,')) else None)))
        if kept_r and _path_present(dest) is True:
            rep['kept'].append({'item': item, 'reason': f'tab closed, folder kept: {kept_r}' if closed_tabs else kept_r})
            return 'kept'
        return _record_folder_error(dest, closed_tabs, exc, item, rep, 'system_error')
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        return _record_folder_error(dest, closed_tabs, exc, item, rep, 'folder_error')
    _record_removal(rep, 'folder', dest.name, f"removed folder {rn} {dest.name} commit={p['sha'][:12]} ({p['sha']}) {tag}",
                    p['sha'], p['pr'], on_log, target=p['target'] if no_pod else None, github_kept=no_pod)
    try:
        _delete_local_branch(rn, root, p['branch'], p['sha'], p['target'], p['pr'], rep, on_log, keep=keep, keep_path=keep_path, require_keep_list=require_keep_list)
    except _BranchDeleteError as exc:
        rep['errors'].append(f"{item}: folder removed, local branch {p['branch']} delete error: {exc}")
        return 'removed_with_error'
    except (tc.ReadError, ValueError, OSError, subprocess.SubprocessError) as exc:
        rep['errors'].append(f"{item}: folder removed, local branch {p['branch']} delete error: {exc}")
        return 'removed_with_system_error' if isinstance(exc, tc.ReadError) else 'removed_with_error'
    return 'removed'

def run_cleanup(*, projects: list[str] | None = None, apply: bool = False, max_folders: int = MAX_FOLDERS_PER_RUN,
                lock_path: pathlib.Path | None = None, keep: set[str] | frozenset[str] = frozenset(),
                keep_path: pathlib.Path | None = None, require_keep_list: bool = False, on_log=None, on_preview=None) -> dict[str, Any]:
    if apply and os.geteuid() == 0: raise ValueError('Finished-job cleanup apply runs only as the owner account, never as root.')
    repos = list(c.config()['repos']) if projects is None else list(projects)
    remaining, res = max_folders, {'mode': 'apply' if apply else 'preview', 'projects': {}}
    with cleanup_lock(lock_path):
        for repo in repos:
            rep: dict[str, Any] = {'project': repo, 'keep_list': None, 'would_remove': [], 'removed': [], 'kept': [], 'left_over': [], 'logs': [], 'errors': []}
            res['projects'][repo] = rep
            try:
                rn, root = wt.registered(repo), wt.roots(wt.registered(repo))[0]
                if not root.is_dir(): continue
                wt_rows = tc._worktrees(root)
            except (tc.ReadError, ValueError, OSError, subprocess.SubprocessError) as exc:
                rep['errors'].append(str(exc))
                continue
            task_rows = [(dest, br, row) for row in wt_rows
                         for dest, br in ((pathlib.Path(row['worktree']), str(row.get('branch', '')).removeprefix('refs/heads/') or None),)
                         if not _is_excluded(rn, root, dest, br)]
            try:
                keep_paths, keep_branches, keep_found = read_keep_list(keep_path, require=require_keep_list)
                rep['keep_list'] = str((c.HOME / KEEP_LIST_REL) if keep_path is None else pathlib.Path(keep_path)) if keep_found else 'no keep list found'
            except (tc.ReadError, OSError, ValueError) as exc:
                rep['keep_list'] = 'missing' if 'Keep list missing;' in str(exc) else 'unreadable'
                rep['errors'].append(str(exc))
                rep['kept'].extend({'item': f'worktree:{d.name}', 'reason': str(exc)} for d, _, _ in task_rows)
                continue
            try: snap = tc._snapshot(rn, root, wt_rows)
            except (tc.ReadError, ValueError, OSError, subprocess.SubprocessError) as exc:
                rep['errors'].append(str(exc))
                rep['kept'].extend({'item': f'worktree:{d.name}', 'reason': str(exc)} for d, _, _ in task_rows)
                continue
            plans: list[dict[str, Any]] = []
            for dest, br, row in task_rows:
                if str(dest) in snap['roles']['roles']: continue
                if why := _is_excluded(rn, root, dest, br, snap['roles'], keep, keep_paths, keep_branches):
                    rep['kept'].append({'item': f'worktree:{dest.name}', 'reason': why}); continue
                meta: dict[str, Any] = {}
                item, err = tc._evaluate(root, dest, row, snap, meta=meta)
                if err: rep['errors'].append(err); rep['kept'].append({'item': f'worktree:{dest.name}', 'reason': item['reason']})
                elif item['status'] != 'can_go': rep['kept'].append({'item': f'worktree:{dest.name}', 'reason': item['reason']})
                else: plans.append({'dest': dest, 'id': meta['id'], 'branch': item['branch'], 'sha': item['commit'], 'pr': item['pr'], 'target': meta['target'], 'tabs': meta['tabs']})
            if rep['errors']:
                rep['kept'].extend({'item': f"worktree:{p['dest'].name}", 'reason': 'project read error; no folder removed'} for p in plans)
                plans.clear()
            for p in plans:
                extra = {'target': p['target'], 'github_branch': 'kept'} if p['pr'] is None else {}
                rep['would_remove'].extend([
                    *({'kind': 'tab', 'name': t['handle'], 'worktree': p['dest'].name, 'commit': p['sha'], 'pr': p['pr'], **extra} for t in p['tabs']),
                    {'kind': 'folder', 'name': p['dest'].name, 'commit': p['sha'], 'pr': p['pr'], **extra},
                    {'kind': 'local-branch', 'name': p['branch'], 'commit': p['sha'], 'pr': p['pr'], **extra},
                ])
            if on_preview: on_preview({'mode': 'preview', 'projects': {rn: {k: list(v) if isinstance(v, list) else v for k, v in rep.items()}}})
            if not apply: continue
            for idx, p in enumerate(plans):
                if remaining <= 0:
                    rep['left_over'].extend(x['dest'].name for x in plans[idx:])
                    break
                try: outcome = _apply_one(rn, root, p, rep, keep, keep_path, on_log, require_keep_list=require_keep_list)
                except tc.ReadError as exc:
                    rep['kept'].append({'item': f"worktree:{p['dest'].name}", 'reason': str(exc)})
                    rep['errors'].append(f"worktree:{p['dest'].name}: {exc}")
                    break
                except (ValueError, OSError, subprocess.SubprocessError) as exc:
                    rep['errors'].append(f"worktree:{p['dest'].name}: {exc}")
                    continue
                if outcome in ('removed', 'removed_with_error', 'removed_with_system_error'): remaining -= 1
                if outcome in ('system_error', 'removed_with_system_error'): break
    return res

def format_text(report: dict[str, Any], *, include_logs: bool = True, include_preview: bool = True) -> str:
    lines: list[str] = []
    for repo, d in report['projects'].items():
        lines.append(f"Finished-job cleanup ({report['mode']}): {repo}")
        if d.get('keep_list') is not None: lines.append(f"  keep list: {d['keep_list']}")
        if include_preview:
            for w in d['would_remove']:
                tag = f" [pr#{w['pr']}]" if w.get('pr') is not None else (f" [target={w['target']}; GitHub branch kept]" if w.get('target') else '')
                lines.append(f"  would remove {w['kind']} {w['name']} commit={w['commit'][:12]} ({w['commit']}){tag}")
        if include_logs: lines.extend(f'  {l}' for l in d['logs'])
        elif d['removed']: lines.append(f"  removed: {len(d['removed'])} item(s)")
        lines.extend(f"  stays: {k['item']} — {k['reason']}" for k in d['kept'])
        if d['left_over']: lines.append(f"  left over (cap {MAX_FOLDERS_PER_RUN}): " + ', '.join(d['left_over']))
        lines.extend(f'  error: {e}' for e in d['errors'])
        if not (d['would_remove'] or d['removed'] or d['logs'] or d['kept'] or d['left_over'] or d['errors']):
            lines.append('  no task folders.')
    return '\n'.join(lines)

def main(argv: list[str] | None = None, *, keep_path: pathlib.Path | None = None, lock_path: pathlib.Path | None = None) -> int:
    rest, applied = c.take_apply(argv)
    if not applied and rest[-2:] == ['apply', '--json']: rest, applied = [*rest[:-2], '--json'], True
    ap = argparse.ArgumentParser(prog='omctl tasks clean', description='Preview or clean finished delivered task folders.')
    ap.add_argument('project', nargs='?', help='Registered repository (required for apply)')
    ap.add_argument('--json', action='store_true', dest='as_json')
    args = ap.parse_args(rest)
    c.require_host(c.DEV_HOST, root=False)
    c.require_owner('omctl tasks clean')
    if applied and not args.project:
        print('apply requires an explicit PROJECT name (for example: omctl tasks clean os apply).', file=sys.stderr)
        return 2
    projects = [wt.registered(args.project)] if args.project else None
    if applied:
        try: read_keep_list(keep_path, require=True)
        except tc.ReadError as exc:
            print(str(exc), file=sys.stderr)
            return 3
    on_preview = ((lambda prev: print(format_text(prev, include_logs=False), file=sys.stderr)) if args.as_json
                  else (lambda prev: print(format_text(prev, include_logs=False)))) if applied else None
    on_log = (lambda line: print(f'  {line}')) if (applied and not args.as_json) else None
    try:
        rep = run_cleanup(projects=projects, apply=applied, lock_path=lock_path, keep_path=keep_path,
                          require_keep_list=applied, on_log=on_log, on_preview=on_preview)
    except CleanupBusy as exc:
        print(str(exc), file=sys.stderr)
        return 3
    except (tc.ReadError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if args.as_json: print(json.dumps(rep, sort_keys=True))
    elif applied: print(format_text(rep, include_logs=False, include_preview=False))
    else: print(format_text(rep, include_logs=False))
    return 1 if any(d['errors'] for d in rep['projects'].values()) else 0

if __name__ == '__main__':
    sys.exit(main())
