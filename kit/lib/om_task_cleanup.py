"""Small finished-job cleanup: clear delivered, merged, empty-status task folders (#438)."""
from __future__ import annotations

import argparse, collections, contextlib, fcntl, json, os, pathlib, re, stat, subprocess, sys, time
from typing import Any

if __name__ == '__main__':
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import om_core as c, om_pod_reads as pod_reads, om_worktree as wt

MAX_FOLDERS_PER_RUN = 5
OID_RE = re.compile(r'[0-9a-f]{40}(?:[0-9a-f]{24})?\Z')
GITHUB_RE = re.compile(
    r'(?:https://([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)/|git@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+):'
    r'|ssh://git@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)/)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?\Z'
)
_GIT_OPS = frozenset({'rebase-merge', 'rebase-apply', 'sequencer', 'MERGE_HEAD', 'CHERRY_PICK_HEAD',
                      'REVERT_HEAD', 'BISECT_LOG', 'BISECT_START', 'BISECT_NAMES'})
_PROTECTED = ('os/', 'release/', 'train/')

class ReadError(ValueError): pass   # failed or incomplete Git/GitHub/Pod/Orca/proc read
class CleanupBusy(ValueError): pass # another cleanup run already holds the lock

def _run(argv: list[str], *, env: dict[str, str] | None = None) -> tuple[int, str, str]:
    try:
        p = subprocess.run(c.as_owner(argv) if os.geteuid() == 0 else list(argv), stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30.0, env=env)
        return p.returncode, p.stdout, p.stderr
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ReadError(f'Command {argv[0]} failed: {exc}') from None

def _git(directory: pathlib.Path, *args: str, ok: bool = False) -> Any:
    rc, out, err = _run(['git', '-C', str(directory), *args])
    if ok and (rc != 0 or err.strip()): raise ReadError(f'git {args[0]} failed.')
    return out if ok else (rc, out, err)

def _json_cmd(argv: list[str], label: str, *, env: dict[str, str] | None = None) -> Any:
    rc, out, _ = _run(argv, env=env)
    try: data = pod_reads.loads(out) if rc == 0 else None
    except (ValueError, RecursionError): data = None
    if rc != 0 or data is None: raise ReadError(f'{label} failed or malformed (exit {rc}).')
    return data

def _state(*args: str) -> dict[str, Any]:
    if os.geteuid() == 0:
        import om_cleanup_state as cs
        calls = {'role-reservations': lambda: cs.role_snapshot(args[1]), 'presentation': lambda: cs.presentation_records(args[1]),
                 'terminal-cwds': cs.terminal_cwds, 'folder-procs': lambda: cs.folder_procs(args[1])}
        try: return calls[args[0]]()
        except Exception as exc: raise ReadError(f'State read {args[0]} failed: {exc}') from None  # noqa: BLE001
    data = _json_cmd(['sudo', '-n', '/usr/bin/python3', '-I', str(c.INSTALLED / 'lib/om_cleanup_state.py'), *args], f'State read {args[0]}')
    if not isinstance(data, dict): raise ReadError(f'State read {args[0]} malformed.')
    return data

def _orca(*words: str) -> dict[str, Any]:
    from om_orca_names import local_orca_env
    rep = _json_cmd(['orca-ide', *words, '--json'], f'Orca {words[0]} {words[1]}', env=local_orca_env())
    if not isinstance(rep, dict) or rep.get('ok') is not True: raise ReadError(f'Orca {words[0]} {words[1]} returned not-ok.')
    return rep

def _gh(endpoint: str, *, paginate: bool = False, hostname: str = 'github.com') -> Any:
    data = _json_cmd(['gh', 'api', '--hostname', hostname, *(['--paginate', '--slurp'] if paginate else []), endpoint], f'GitHub API {endpoint}')
    if paginate and (not isinstance(data, list) or any(not isinstance(p, list) for p in data)):
        raise ReadError(f'GitHub API {endpoint} paginated response malformed.')
    return [i for p in data for i in p] if paginate else data

def _pod_all(env: dict[str, str] | None = None) -> tuple[int, str]:
    return _run([c.pod_bin(), 'status', '--all', '--json'], env=wt._canonical_pod_env() if env is None else env)[:2]

@contextlib.contextmanager
def cleanup_lock(lock_path: pathlib.Path | None = None):
    if os.geteuid() == 0:
        yield
        return
    target = (c.HOME / '.local/state/om/task-cleanup.lock') if lock_path is None else pathlib.Path(lock_path)
    if not target.is_absolute() or '..' in target.parts: raise ReadError('Unsafe cleanup lock path.')
    uid, dfd, fd = os.geteuid(), -1, -1
    try:
        if (dfd := pod_reads._open_dir_no_follow(target.parent)) is None:
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            dfd = pod_reads._open_dir_no_follow(target.parent)
        if dfd is None or (dst := os.fstat(dfd)).st_uid not in (0, uid) or ((dst.st_mode & 0o002) and not (dst.st_mode & stat.S_ISVTX)):
            raise ReadError('Unsafe or unreadable cleanup lock directory.')
        fd = os.open(target.name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, 0o600, dir_fd=dfd)
        os.close(dfd)
        dfd = -1
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != uid or (st.st_mode & 0o022):
            raise ReadError('Unsafe cleanup lock file.')
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    except BlockingIOError: raise CleanupBusy('Another finished-job cleanup run is already active.') from None
    except (pod_reads.Problem, OSError) as exc: raise ReadError(f'Cannot open cleanup lock: {exc}') from None
    finally:
        for h in (dfd, fd):
            if h >= 0: os.close(h)

def _hit(value: Any, dest: pathlib.Path) -> bool:
    return isinstance(value, str) and wt._path_matches(value, dest)

def _repo_lock(root: pathlib.Path, branch: str) -> str | None:
    return next((r for r in ('packed-refs.lock', 'shallow.lock', 'config.lock', f'refs/heads/{branch}.lock') if (root / '.git' / r).exists()), None)

def _protected_branch(branch: str | None, roles: dict[str, Any]) -> bool:
    import om_coordinator_launch as launch
    return bool(branch and (branch in ('main', 'master') or branch.startswith(_PROTECTED)
                            or branch in roles['branches'] or launch.is_reserved_role_branch(branch)))

def _origin_repo(root: pathlib.Path) -> tuple[str, str]:
    u1 = [s for l in _git(root, 'config', '--get-all', 'remote.origin.url', ok=True).splitlines() if (s := l.strip())]
    u2 = [s for l in _git(root, 'remote', 'get-url', '--all', 'origin', ok=True).splitlines() if (s := l.strip())]
    m1, m2 = (GITHUB_RE.fullmatch(u1[0]) if len(u1) == 1 else None), (GITHUB_RE.fullmatch(u2[0]) if len(u2) == 1 else None)
    if not m1 or not m2:
        raise ReadError('Origin fetch URL is unreadable, ambiguous or not a verified GitHub repository.')
    h1, s1 = (m1.group(1) or m1.group(2) or m1.group(3)).lower(), m1.group(4)
    h2, s2 = (m2.group(1) or m2.group(2) or m2.group(3)).lower(), m2.group(4)
    if (h1, s1.lower()) != (h2, s2.lower()):
        raise ReadError('Origin effective fetch URL does not match configured repository.')
    return h1, s1

def _worktrees(root: pathlib.Path) -> list[dict[str, Any]]:
    rows = wt.entries(_git(root, 'worktree', 'list', '--porcelain', ok=True))
    if not rows or len({r.get('worktree') for r in rows}) != len(rows) or any(
            not isinstance(r.get('worktree'), str) or not r['worktree'].startswith('/')
            or (not r.get('bare') and (not OID_RE.fullmatch(str(r.get('HEAD', ''))) or (bool(r.get('branch')) == bool(r.get('detached')))))
            for r in rows):
        raise ReadError('Malformed or incomplete git worktree list output.')
    return rows

def _quick_local_check(root: pathlib.Path, dest: pathlib.Path, expected_id: tuple[int, int] | None,
                       sha: str, branch: str) -> tuple[tuple[int, int] | None, str | None]:
    try:
        st = dest.lstat()
    except OSError:
        return None, 'folder missing before removal'
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return None, 'folder missing or symlink'
    cur_id = (st.st_dev, st.st_ino)
    if expected_id is not None and cur_id != expected_id:
        return None, 'folder identity changed since preview'
    row = next((r for r in _worktrees(root) if r['worktree'] == str(dest)), None)
    if row is None or row['HEAD'] != sha or str(row.get('branch', '')).removeprefix('refs/heads/') != branch:
        return None, 'worktree HEAD or branch changed since preview'
    if row.get('locked'):
        return None, f"Git worktree locked ({row['locked'] if isinstance(row['locked'], str) else 'locked'})"
    try:
        dg = (dest / '.git').lstat()
        txt = (dest / '.git').read_text(encoding='utf-8').strip() if not stat.S_ISLNK(dg.st_mode) and stat.S_ISREG(dg.st_mode) else ''
        if not txt.startswith('gitdir: '):
            raise ReadError(f'Malformed .git pointer in {dest.name}.')
        gd = pathlib.Path(txt[8:].strip())
        gd = gd if gd.is_absolute() else (dest / gd).resolve()
        if not gd.is_dir() or (root / '.git' / 'worktrees').resolve() not in gd.resolve().parents:
            raise ReadError(f'Worktree gitdir outside repository in {dest.name}.')
        names = sorted(p.name for p in gd.iterdir())
    except OSError as exc:
        raise ReadError(f'Cannot inspect Git metadata for {dest.name}: {exc}') from None
    if bad := next((n for n in names if n == 'locked' or n.endswith('.lock') or n in _GIT_OPS), None):
        return None, f'Git lock or operation in progress ({bad})'
    if bad_r := _repo_lock(root, branch):
        return None, f'Git lock present ({bad_r})'
    if status := _git(dest, 'status', '--porcelain=v1', '-z', '--untracked-files=all', '--ignored=matching', '--ignore-submodules=none', ok=True):
        return None, f"working tree not empty ({next((t[3:] for t in status.split(chr(0)) if len(t) >= 4), 'unknown')})"
    if bad_v := next((e for e in _git(dest, 'ls-files', '-v', '-z', ok=True).split('\0') if e and (len(e) < 3 or e[1] != ' ' or e[0] != 'H')), None):
        return None, f'hidden index flag ({bad_v[:2].strip()}): {bad_v[2:]}'
    if (dest / '.gitmodules').exists() or any(e.startswith('160000 ') for e in _git(dest, 'ls-files', '--stage', '-z', ok=True).split('\0') if e):
        return None, 'submodule present'
    fp = _state('folder-procs', str(dest))
    if type(fp.get('held')) is not bool: raise ReadError('Folder processes malformed.')
    return (None, str(fp.get('reason') or 'live process in folder')) if fp['held'] else (cur_id, None)

def _is_ended_coordinator(row: dict[str, Any], dest: pathlib.Path, pres: list[dict], cwd_map: dict) -> bool:
    tid, handle = row.get('tabId'), row['handle']
    if (row.get('executionHostId') not in (None, 'local') or row.get('connected') is not False
            or row.get('verdict') != 'exited' or not isinstance(tid, str) or not tid or not _hit(row.get('worktreePath'), dest)):
        return False
    pane = f"{tid}:{row['leafId']}" if isinstance(row.get('leafId'), str) and row['leafId'] else None
    if any(pane is None or p.get('pane') == pane for p in cwd_map.get(handle, ())):
        return False
    if any(x.get('role') == 'coordinator' and _hit(x.get('worktree'), dest) and x.get('terminal') == handle for x in pres):
        return True
    try:
        import om_coordinator_launch as launch
        from om_roles_thin import read_status_file
        rec = read_status_file(launch.coordinator_status_path(str(dest), handle))
        term = rec.get('terminal') or {} if launch._valid_coordinator_record(rec) else {}
        return (term.get('handle') == handle and _hit(term.get('worktreePath'), dest)
                and term.get('tabId') == row.get('tabId') and term.get('leafId') == row.get('leafId')
                and row.get('incarnationId') in (None, term.get('incarnationId')))
    except Exception:  # noqa: BLE001
        return False

def _inspect_orca(dest: pathlib.Path, pres: list[dict], *, allow_tabs: set[str] | None) -> tuple[list[tuple[str, str]], str | None]:
    from om_admin_fam_pod import complete_local_scope
    from om_orca_names import ORCA_SNAPSHOT_LIMIT
    from om_start_ready import _valid_inventory_paging
    terms = _orca('terminal', 'list', '--environment', 'local', '--limit', str(ORCA_SNAPSHOT_LIMIT)).get('result')
    rows = terms.get('terminals') if isinstance(terms, dict) else None
    if (not isinstance(rows, list) or not _valid_inventory_paging(terms, rows) or not complete_local_scope(terms.get('hostScope') or {})
            or any(not isinstance(r, dict) or not isinstance(r.get('handle'), str) or not r['handle'] for r in rows)
            or len({r['handle'] for r in rows}) != len(rows)):
        raise ReadError('Orca terminal list is incomplete, malformed or has duplicate handles.')
    cwd_map = _state('terminal-cwds').get('terminals')
    if not isinstance(cwd_map, dict) or any(not isinstance(h, str) or not isinstance(ps, list)
                                            or any(not isinstance(i, dict) or not isinstance(i.get('cwd'), str) or not i['cwd'].startswith('/') for i in ps)
                                            for h, ps in cwd_map.items()):
        raise ReadError('Orca terminal process cwds malformed.')
    tab_counts = collections.Counter(r['tabId'] for r in rows if isinstance(r.get('tabId'), str) and r['tabId'])
    closable, skip_handles = [], set()
    for r in rows:
        if r.get('executionHostId') not in (None, 'local'):
            continue
        in_wt, in_cwd = _hit(r.get('worktreePath'), dest), _hit(r.get('cwd'), dest)
        in_live = any(wt._path_matches(p['cwd'], dest) for p in cwd_map.get(r['handle'], ()))
        if not (in_wt or in_cwd or in_live):
            continue
        if in_live or not in_wt:
            return [], f"live or foreign Orca terminal {r['handle']}"
        if allow_tabs is not None and r.get('tabId') not in allow_tabs:
            return [], f"unexpected Orca terminal {r['handle']} appeared after preview"
        if not _is_ended_coordinator(r, dest, pres, cwd_map):
            return [], f"live or unverified Orca terminal {r['handle']}"
        if tab_counts[r['tabId']] != 1:
            return [], f"multi-pane Orca tab {r['tabId']}"
        skip_handles.add(r['handle'])
        closable.append((r['handle'], r['tabId']))
    kept = [r for r in rows if r['handle'] not in skip_handles]
    trimmed = {'terminals': kept, 'totalCount': len(kept), 'hasMore': False, 'truncated': False, 'hostScope': terms['hostScope']}
    try:
        wt.assert_not_in_use(dest, pod_runner=_pod_all, orca_runner=lambda: trimmed,
                             cwd_runner=lambda: cwd_map, agent_runner=lambda: _orca('agent', 'list', '--environment', 'local').get('result'))
    except ValueError as exc:
        msg = str(exc)
        if ' is still in use by ' in msg and ' Also: ' not in msg:
            return [], msg.split(' is still in use by ', 1)[1].split('. ', 1)[0]
        raise ReadError(msg) from None
    return closable, None

def _snapshot(repo: str, root: pathlib.Path) -> dict[str, Any]:
    host, slug = _origin_repo(root)
    roles, pres_d = _state('role-reservations', repo), _state('presentation', repo)
    if not isinstance(roles.get('roles'), dict) or not isinstance(roles.get('branches'), dict) or not isinstance(pres_d.get('records'), list):
        raise ReadError('Role or presentation state malformed.')
    try:
        uid = c.uidgid()[0] if os.geteuid() == 0 else os.geteuid()
        pod_logs, probs = pod_reads.read_all_objective_logs(pod_reads.pod_objectives_home(home=c.HOME, env={}), owner_uid=uid)
    except (pod_reads.Problem, KeyError, OSError, ValueError) as exc:
        raise ReadError(f'Pod objective logs unreadable: {exc}') from None
    if probs:
        raise ReadError(f"Pod objective logs have problems ({probs[0].get('code', 'unreadable')}).")
    envs = [wt._canonical_pod_env()] + ([alt] if os.geteuid() != 0 and (alt := wt._caller_alt_pod_env()) else [])
    open_pod = []
    for env in envs:
        try:
            for row in pod_reads.objectives(*_pod_all(env)):
                if row.problem is not None: raise ReadError(f'Pod objective {row.objective} unreadable: {row.problem}')
                open_pod.append(row)
        except (pod_reads.Problem, ValueError, TypeError) as exc:
            raise ReadError(f'Pod status unreadable: {exc}') from None
    pr_rows = _gh(f'repos/{slug}/pulls?state=open&per_page=100', paginate=True, hostname=host)
    if not isinstance(pr_rows, list) or any(not isinstance(p, dict) or type(p.get('number')) is not int or p.get('state') != 'open'
                                            or not isinstance(p.get('head'), dict) or not isinstance(p.get('base'), dict)
                                            or not isinstance(p['head'].get('ref'), str) or not isinstance(p['base'].get('ref'), str) for p in pr_rows):
        raise ReadError('Open PR list malformed.')
    return {'host': host, 'slug': slug, 'roles': roles, 'pres': pres_d['records'], 'pod_logs': pod_logs, 'open_pod': open_pod,
            'wt_rows': _worktrees(root), 'open_h': {p['head']['ref']: p['number'] for p in pr_rows}, 'open_b': {p['base']['ref']: p['number'] for p in pr_rows}}

def _evaluate(root: pathlib.Path, dest: pathlib.Path, wt_row: dict, snap: dict, *, allow_tabs: set[str] | None = None) -> tuple[dict | None, str | None]:
    br, sha, slug_key = str(wt_row.get('branch', '')).removeprefix('refs/heads/') or None, wt_row['HEAD'], pod_reads.key(snap['slug']).lower()
    same_repo = lambda v: bool(v) and pod_reads.key(str(v)).lower() == slug_key
    if not br: return None, 'detached HEAD (no branch)'
    if br in snap['open_h'] or br in snap['open_b']: return None, f"open PR #{snap['open_h'].get(br) or snap['open_b'].get(br)} uses branch"
    wt_logs = [l for l in snap['pod_logs'] if _hit(l.get('worktree'), dest)]
    key_ts = lambda l: (str(l.get('last_at') or ''), str(l.get('opened') or ''))
    if not wt_logs or any(l.get('state') == 'open' for l in wt_logs): return None, 'Pod objective not ended by delivery'
    tops = [l for l in wt_logs if key_ts(l) == max(key_ts(x) for x in wt_logs)]
    if len(tops) != 1: return None, 'ambiguous Pod objective history for folder'
    top = tops[0]
    if (top.get('state') != 'closed' or top.get('dropped') is not False or top.get('seat') or top.get('delivery') == 'none'
            or type(top.get('pr')) is not int or not same_repo(top.get('repository')) or top.get('branch') != br):
        return None, 'Pod objective not ended by delivery'
    pr_num, obj_id = top['pr'], top.get('objective')
    blk = (next((r.objective for r in snap['open_pod'] if _hit(r.worktree, dest)
                 or (same_repo(r.repository) and (br in (r.branch, r.target) or r.pr == pr_num))), None)
           or next((l.get('objective') for l in snap['pod_logs'] if l.get('state') == 'open' and same_repo(l.get('repository'))
                    and (br in (l.get('branch'), l.get('target')) or l.get('pr') == pr_num)), None))
    if blk: return None, f'open Pod objective {blk}'
    other_wts = [pathlib.Path(r['worktree']) for r in snap['wt_rows'] if r['worktree'] != str(dest)]
    if any(l.get('worktree') and same_repo(l.get('repository')) and (l.get('pr') == pr_num or l.get('objective') == obj_id)
           and any(_hit(l['worktree'], ow) for ow in other_wts) for l in snap['pod_logs']):
        return None, f'another worktree also belongs to PR #{pr_num}'
    pr = _gh(f"repos/{snap['slug']}/pulls/{pr_num}", paginate=False, hostname=snap['host'])
    if (not isinstance(pr, dict) or pr.get('number') != pr_num or pr.get('state') not in ('open', 'closed')
            or not isinstance(pr.get('head'), dict) or not OID_RE.fullmatch(str(pr['head'].get('sha', ''))) or 'merged_at' not in pr):
        raise ReadError(f'Pull request #{pr_num} response malformed.')
    if pr['state'] != 'closed' or not isinstance(pr['merged_at'], str) or not pr['merged_at']: return None, f'PR #{pr_num} is not merged'
    if pr['head']['sha'] != sha: return None, f'PR #{pr_num} head differs from folder HEAD ({sha[:12]})'
    tabs, holder = _inspect_orca(dest, snap['pres'], allow_tabs=allow_tabs)
    if holder: return None, holder
    dev_ino, reason = _quick_local_check(root, dest, None, sha, br)
    return (None, reason or 'folder missing') if (reason or dev_ino is None) else ({'dest': dest, 'id': dev_ino, 'branch': br, 'sha': sha, 'pr': pr_num, 'tabs': tabs}, None)

def _record_removal(rep: dict, kind: str, name: str, line: str, sha: str, pr: int | None, on_log) -> None:
    rep['removed'].append({'kind': kind, 'name': name, 'commit': sha, **({'pr': pr} if pr is not None else {})})
    rep['logs'].append(line)
    if on_log: on_log(line)

def _delete_local_branch(repo: str, root: pathlib.Path, br: str, sha: str, roles: dict, rep: dict, on_log) -> None:
    if _protected_branch(br, roles):
        return
    if not br or br.startswith('-') or _git(root, 'check-ref-format', '--branch', br)[0] != 0:
        raise ValueError('Unsafe or invalid Git branch name.')
    if (rc_sym := _git(root, 'symbolic-ref', '-q', f'refs/heads/{br}')[0]) not in (0, 1):
        raise ReadError(f'git symbolic-ref failed for {br}.')
    rc_v, out_v, err_v = _git(root, 'rev-parse', '--verify', f'refs/heads/{br}')
    if (rc_sym == 0 or rc_v != 0 or err_v.strip() or out_v.strip() != sha
            or any(str(r.get('branch', '')).removeprefix('refs/heads/') == br for r in _worktrees(root)) or _repo_lock(root, br)):
        rep['kept'].append({'item': f'branch:{br}', 'reason': 'local branch changed, locked, aliased or checked out'})
        return
    rc_d, out_d, err_d = _git(root, 'update-ref', '--no-deref', '-d', f'refs/heads/{br}', sha)
    if rc_d != 0:
        raise ValueError(f'git update-ref -d failed: {(err_d or out_d).strip()[:120]}')
    _record_removal(rep, 'local-branch', br, f'removed local-branch {repo} {br} commit={sha[:12]} ({sha})', sha, None, on_log)

def _apply_one(rn: str, root: pathlib.Path, p: dict, rep: dict, on_log) -> bool:
    dest, item = p['dest'], f"worktree:{p['dest'].name}"
    s2 = _snapshot(rn, root)
    r2w = next((r for r in s2['wt_rows'] if r['worktree'] == str(dest)), None)
    c2, r2 = ((None, 'changed since preview')
              if (r2w is None or r2w['HEAD'] != p['sha'] or str(r2w.get('branch', '')).removeprefix('refs/heads/') != p['branch'])
              else _evaluate(root, dest, r2w, s2, allow_tabs={tid for _, tid in p['tabs']}))
    if r2 or c2 is None or c2['id'] != p['id'] or c2['pr'] != p['pr']:
        rep['kept'].append({'item': item, 'reason': r2 or 'changed since preview'})
        return False
    for h, _ in p['tabs']:
        _orca('terminal', 'close', '--environment', 'local', '--terminal', h, '--tab')
        _record_removal(rep, 'tab', h, f"removed tab {rn} {dest.name} {h} commit={p['sha'][:12]} ({p['sha']}) [pr#{p['pr']}]", p['sha'], p['pr'], on_log)
    if p['tabs'] and (still := _inspect_orca(dest, s2['pres'], allow_tabs=set())[1]):
        rep['kept'].append({'item': item, 'reason': f'tab closed, folder kept: {still}'})
        return False
    def _final() -> None:
        if reason := _quick_local_check(root, dest, p['id'], p['sha'], p['branch'])[1]: raise ValueError('kept: ' + reason)
    try:
        _final()
        if (cmd := wt.plan('remove', rn, dest.name)) is None: raise ValueError('kept: folder missing before removal')
        wt._apply_worktree(cmd, rn, dest.name, None, None, final_check=_final)
    except ValueError as exc:
        msg = str(exc)
        kept_r = (msg[6:] if msg.startswith('kept: ') else (msg.split(' is still in use by ', 1)[1].split('. ', 1)[0]
                  if ' is still in use by ' in msg and ' Also: ' not in msg
                  else (msg if any(t in msg for t in ('checkout lock', 'Dirty/uninspectable', ' is locked,')) else None)))
        if not kept_r: raise
        rep['kept'].append({'item': item, 'reason': f'tab closed, folder kept: {kept_r}' if p['tabs'] else kept_r})
        return False
    _record_removal(rep, 'folder', dest.name, f"removed folder {rn} {dest.name} commit={p['sha'][:12]} ({p['sha']}) [pr#{p['pr']}]", p['sha'], p['pr'], on_log)
    _delete_local_branch(rn, root, p['branch'], p['sha'], s2['roles'], rep, on_log)
    return True

def run_cleanup(*, projects: list[str] | None = None, apply: bool = False, max_folders: int = MAX_FOLDERS_PER_RUN,
                lock_path: pathlib.Path | None = None, on_log=None, on_preview=None) -> dict[str, Any]:
    if apply and os.geteuid() == 0: raise ValueError('Finished-job cleanup apply runs only as the owner account, never as root.')
    import om_coordinator_launch as launch
    repos = list(c.config()['repos']) if projects is None else list(projects)
    remaining, res = max_folders, {'mode': 'apply' if apply else 'preview', 'projects': {}}
    with cleanup_lock(lock_path):
        for repo in repos:
            rep: dict[str, Any] = {'project': repo, 'would_remove': [], 'removed': [], 'kept': [], 'left_over': [], 'logs': [], 'errors': []}
            res['projects'][repo] = rep
            try:
                rn = wt.registered(repo)
                root, _ = wt.roots(rn)
                if not root.is_dir(): continue
                snap, plans = _snapshot(rn, root), []
                for row in snap['wt_rows']:
                    dest, br = pathlib.Path(row['worktree']), str(row.get('branch', '')).removeprefix('refs/heads/') or None
                    if (dest == root or dest.parent != c.HOME / 'worktrees' / rn
                            or dest.name in ('lead', 'director', 'analysts') or str(dest) in snap['roles']['roles']
                            or _protected_branch(br, snap['roles'])
                            or launch.reserved_role_worktree_reason(dest, branch=br, worktrees_root=c.HOME / 'worktrees')): continue
                    cand, reason = _evaluate(root, dest, row, snap)
                    rep['kept'].append({'item': f'worktree:{dest.name}', 'reason': reason or 'ineligible'}) if (reason or not cand) else plans.append(cand)
            except (ReadError, ValueError, OSError) as exc:
                rep['kept'].clear()
                rep['errors'].append(str(exc))
                continue
            for p in plans:
                rep['would_remove'].extend([*({'kind': 'tab', 'name': h, 'worktree': p['dest'].name, 'commit': p['sha'], 'pr': p['pr']} for h, _ in p['tabs']),
                                            {'kind': 'folder', 'name': p['dest'].name, 'commit': p['sha'], 'pr': p['pr']},
                                            {'kind': 'local-branch', 'name': p['branch'], 'commit': p['sha'], 'pr': p['pr']}])
            if on_preview: on_preview({'mode': 'preview', 'projects': {rn: dict(rep)}})
            if not apply: continue
            for idx, p in enumerate(plans):
                if remaining <= 0:
                    rep['left_over'].extend(x['dest'].name for x in plans[idx:])
                    break
                try:
                    if _apply_one(rn, root, p, rep, on_log): remaining -= 1
                except (ReadError, ValueError) as exc:
                    rep['errors'].append(f"worktree:{p['dest'].name}: {exc}")
                    break
    return res

def hourly_round(*, round_path: pathlib.Path | None = None, lock_path: pathlib.Path | None = None,
                 now: float | None = None, write_round: bool = True) -> dict[str, Any]:
    rep = run_cleanup(apply=False, max_folders=MAX_FOLDERS_PER_RUN, lock_path=lock_path)
    if write_round:
        rp = c.TASK_CLEANUP_ROUND if round_path is None else pathlib.Path(round_path)
        if rp.parent.is_symlink() or rp.is_symlink(): raise ReadError('Refusing symlink for cleanup round file.')
        c.atomic(rp, json.dumps({'at': time.time() if now is None else float(now), 'mode': rep['mode'],
                                 'projects': {r: {k: d[k] for k in ('would_remove', 'removed', 'kept', 'left_over', 'errors')}
                                              for r, d in rep['projects'].items()}}, sort_keys=True), 0o600)
    return rep

def _format_text(report: dict[str, Any], *, include_logs: bool = True, include_preview: bool = True) -> str:
    lines: list[str] = []
    for repo, d in report['projects'].items():
        lines.append(f'Finished-job cleanup ({report["mode"]}): {repo}')
        if include_preview: lines.extend(f"  would remove {r['kind']} {r['name']} commit={r['commit'][:12]} [pr#{r['pr']}]" for r in d['would_remove'])
        if include_logs: lines.extend('  ' + line for line in d['logs'])
        lines.extend(f"  left alone {r['item']}: {r['reason']}" for r in d['kept'])
        if d['left_over']: lines.append(f"  stopped at {MAX_FOLDERS_PER_RUN}-folder limit; {len(d['left_over'])} remaining: {', '.join(d['left_over'])}")
        lines.extend(f'  error: {e}' for e in d['errors'])
        if not any(d[k] for k in ('would_remove', 'removed', 'logs', 'kept', 'left_over', 'errors')): lines.append('  nothing to remove or keep.')
    return '\n'.join(lines)

def main(argv: list[str] | None = None) -> int:
    rest, applied = c.take_apply(list(sys.argv[1:] if argv is None else argv))
    ap = argparse.ArgumentParser(prog='omctl tasks clean', description=__doc__.splitlines()[0])
    ap.add_argument('project', nargs='?', help='Registered repository (required with apply)')
    ap.add_argument('--json', action='store_true', dest='as_json')
    args = ap.parse_args(rest)
    c.require_host(c.DEV_HOST, root=False)
    c.require_owner('omctl tasks clean')
    if applied and not args.project:
        raise ValueError('Manual apply requires a registered PROJECT; refusing to apply across all repositories.')
    rep = run_cleanup(projects=[wt.registered(args.project)] if args.project else None, apply=applied,
                      on_preview=(None if (not applied or args.as_json) else lambda p: print(_format_text(p), flush=True)),
                      on_log=(None if (not applied or args.as_json) else lambda l: print('  ' + l, flush=True)))
    print(json.dumps(rep, sort_keys=True) if args.as_json else _format_text(rep, include_logs=not applied, include_preview=not applied))
    return 1 if any(d['errors'] for d in rep['projects'].values()) else 0

if __name__ == '__main__':
    try: sys.exit(main())
    except (CleanupBusy, ReadError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
