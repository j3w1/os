"""Read-only finished-job cleanup list: report delivered, merged, clean task folders (#438 part 1)."""
from __future__ import annotations

import argparse, collections, datetime, json, os, pathlib, re, sqlite3, stat, subprocess, sys, time, urllib.parse
from typing import Any

if __name__ == '__main__':
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import om_core as c, om_pod_reads as pod_reads, om_worktree as wt

OID_RE = re.compile(r'[0-9a-f]{40}(?:[0-9a-f]{24})?\Z')
ISO_UTC_RE = re.compile(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\Z')
GITHUB_RE = re.compile(r'(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?\Z', re.IGNORECASE)
_GIT_OPS = frozenset({'rebase-merge', 'rebase-apply', 'sequencer', 'MERGE_HEAD', 'CHERRY_PICK_HEAD',
                      'REVERT_HEAD', 'BISECT_LOG', 'BISECT_START', 'BISECT_NAMES'})
_GIT_ENV_STRIP = frozenset({'GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_OBJECT_DIRECTORY', 'GIT_ALTERNATE_OBJECT_DIRECTORIES',
                            'GIT_COMMON_DIR', 'GIT_CONFIG', 'GIT_CONFIG_GLOBAL', 'GIT_CONFIG_SYSTEM', 'GIT_CONFIG_PARAMETERS',
                            'GIT_CONFIG_COUNT', 'GIT_NAMESPACE', 'GIT_SHALLOW_FILE', 'GIT_SUPER_PREFIX'})
_PROTECTED = ('os/', 'release/', 'train/')

class ReadError(ValueError): pass   # failed or incomplete Git/GitHub/Pod/Orca/proc read

def _parse_utc(value: Any) -> datetime.datetime | None:
    if not isinstance(value, str) or not ISO_UTC_RE.fullmatch(value): return None
    try: return datetime.datetime.fromisoformat(value)
    except ValueError: return None
def _run(argv: list[str], *, env: dict[str, str] | None = None) -> tuple[int, str, str]:
    try:
        p = subprocess.run(c.as_owner(argv) if os.geteuid() == 0 else list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30.0, env=env)
        return p.returncode, p.stdout, p.stderr
    except (OSError, subprocess.TimeoutExpired) as exc: raise ReadError(f'Command {argv[0]} failed: {exc}') from None
def _git(directory: pathlib.Path, *args: str, ok: bool = False) -> Any:
    env = {**{k: v for k, v in os.environ.items() if k not in _GIT_ENV_STRIP}, 'GIT_OPTIONAL_LOCKS': '0'}
    rc, out, err = _run(['git', '--no-optional-locks', '-C', str(directory), *args], env=env)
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
        calls = {'role-reservations': lambda: cs.role_snapshot(args[1]), 'presentation': lambda: cs.presentation_records(args[1]), 'terminal-cwds': cs.terminal_cwds, 'folder-procs': lambda: folder_procs(args[1])}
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
def _gh(endpoint: str, *, paginate: bool = False) -> Any:
    data = _json_cmd(['gh', 'api', '--hostname', 'github.com', *(['--paginate', '--slurp'] if paginate else []), endpoint], f'GitHub API {endpoint}')
    if paginate and (not isinstance(data, list) or not data or any(not isinstance(p, list) for p in data)): raise ReadError(f'GitHub API {endpoint} paginated response malformed or empty.')
    return [i for p in data for i in p] if paginate else data

def _pod_all(env: dict[str, str] | None = None) -> tuple[int, str]: return _run([c.pod_bin(), 'status', '--all', '--json'], env=wt._canonical_pod_env() if env is None else env)[:2]

def folder_procs(target: str, *, proc=None) -> dict[str, Any]:
    """Report whether any live process holds an open file, cwd, mmap or bound Unix socket inside a task worktree."""
    import om_retention as ret
    if not isinstance(target, str) or not target.startswith('/') or '..' in pathlib.Path(target).parts:
        raise ValueError('Folder process target must be a clean absolute path.')
    root = pathlib.Path(target)
    if root.parent.parent != c.HOME / 'worktrees' or root.parent.name not in c.config().get('repos', {}):
        raise ValueError('Folder process target must be a registered task worktree.')
    paths, ok, reason = ret._proc_open_paths(proc=proc)
    if not ok: raise ValueError(reason or 'Open-file check (/proc) failed.')
    if (dfd := pod_reads._open_dir_no_follow(root)) is None: raise ValueError('Folder process target is missing or a symlink.')
    os.close(dfd)
    targets = {os.path.normpath(target), os.path.normpath(str(root.resolve()))}
    held = any(isinstance(p, str) and p.startswith('/') and any(n == t or n.startswith(t + os.sep) for t in targets)
               for p in paths for n in (os.path.normpath(p.removesuffix(' (deleted)')),))
    return {'held': held, 'reason': 'live process or socket in folder' if held else ''}

def _same_path(a: Any, b: pathlib.Path) -> bool: return isinstance(a, str) and a.startswith('/') and os.path.realpath(a) == os.path.realpath(str(b))
def _hit(value: Any, dest: pathlib.Path) -> bool: return isinstance(value, str) and wt._path_matches(value, dest)
def _claim_paths(log: dict[str, Any]) -> list[str]: return [p for p in (log.get('worktree'), *(log.get('folders') or ())) if isinstance(p, str) and p.startswith('/')]
def _log_prs(log: dict[str, Any]) -> set[int]: return {p for p in (log.get('pr'), *(log.get('pending_merge_prs') or ()), *(m.get('pr') for m in log.get('merges', ()))) if type(p) is int}

def _protected_branch(branch: str | None, roles: dict[str, Any], default_br: str | None, target_br: str | None = None) -> bool:
    import om_coordinator_launch as launch
    return bool(branch and (branch in ('main', 'master', default_br, target_br) or branch.startswith(_PROTECTED) or branch in roles['branches'] or launch.is_reserved_role_branch(branch)))

def _origin_slug(root: pathlib.Path) -> str:
    u1 = [s for l in _git(root, 'config', '--get-all', 'remote.origin.url', ok=True).splitlines() if (s := l.strip())]
    u2 = [s for l in _git(root, 'remote', 'get-url', '--all', 'origin', ok=True).splitlines() if (s := l.strip())]
    m1, m2 = (GITHUB_RE.fullmatch(u1[0]) if len(u1) == 1 else None), (GITHUB_RE.fullmatch(u2[0]) if len(u2) == 1 else None)
    if not m1 or not m2 or m1.group(1).lower() != m2.group(1).lower():
        raise ReadError('Origin fetch URL is unreadable, ambiguous or not a verified github.com repository.')
    return m1.group(1)

def _worktrees(root: pathlib.Path) -> list[dict[str, Any]]:
    rows = wt.entries(_git(root, 'worktree', 'list', '--porcelain', ok=True))
    if not rows or len({r.get('worktree') for r in rows}) != len(rows) or any(
            not isinstance(r.get('worktree'), str) or not r['worktree'].startswith('/')
            or (not r.get('bare') and (not OID_RE.fullmatch(str(r.get('HEAD', ''))) or (bool(r.get('branch')) == bool(r.get('detached')))))
            for r in rows):
        raise ReadError('Malformed or incomplete git worktree list output.')
    return rows

def _local_check(root: pathlib.Path, dest: pathlib.Path, sha: str, branch: str, *, expected_id: tuple[int, int] | None = None, out: dict[str, Any] | None = None) -> str | None:
    fp = _state('folder-procs', str(dest))
    if type(fp.get('held')) is not bool: raise ReadError('Folder processes malformed.')
    if fp['held']: return str(fp.get('reason') or 'live process in folder')
    try:
        st, dg = dest.lstat(), (dest / '.git').lstat()
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode): return 'folder missing or symlink'
        if expected_id is not None and (st.st_dev, st.st_ino) != expected_id: return 'folder identity changed'
        txt = (dest / '.git').read_text(encoding='utf-8').strip() if not stat.S_ISLNK(dg.st_mode) and stat.S_ISREG(dg.st_mode) else ''
        if not txt.startswith('gitdir: '): raise ReadError(f'Malformed .git pointer in {dest.name}.')
        gd = pathlib.Path(txt[8:].strip())
        gd = (gd if gd.is_absolute() else (dest / gd)).resolve()
        wt_admin, common = (root / '.git' / 'worktrees').resolve(), (root / '.git').resolve()
        if not gd.is_dir() or wt_admin not in gd.parents: raise ReadError(f'Worktree gitdir outside repository in {dest.name}.')
        if out is not None: out.update(id=(st.st_dev, st.st_ino), gd=gd)
        bl_raw, cdir_raw = pathlib.Path((gd / 'gitdir').read_text(encoding='utf-8').strip()), pathlib.Path((gd / 'commondir').read_text(encoding='utf-8').strip())
        backlink, cdir = (bl_raw if bl_raw.is_absolute() else (gd / bl_raw)).resolve(), (cdir_raw if cdir_raw.is_absolute() else (gd / cdir_raw)).resolve()
        if backlink != (dest / '.git').resolve() or cdir != common: raise ReadError(f'Worktree .git backlink or commondir mismatch in {dest.name}.')
        names = sorted(p.name for p in gd.iterdir())
    except OSError as exc: raise ReadError(f'Cannot inspect Git metadata for {dest.name}: {exc}') from None
    rp = _git(dest, 'rev-parse', '--path-format=absolute', '--git-dir', '--git-common-dir', '--show-toplevel', 'HEAD', '--symbolic-full-name', 'HEAD', ok=True).splitlines()
    if len(rp) != 5 or pathlib.Path(rp[0]).resolve() != gd or pathlib.Path(rp[1]).resolve() != common or pathlib.Path(rp[2]).resolve() != dest.resolve() or rp[3] != sha or rp[4] != f'refs/heads/{branch}':
        return 'worktree Git identity, HEAD or branch mismatch'
    if bad := next((n for n in names if n == 'locked' or n.endswith('.lock') or n in _GIT_OPS), None): return f'Git lock or operation in progress ({bad})'
    if bad_r := next((r for r in ('packed-refs.lock', 'shallow.lock', 'config.lock', f'refs/heads/{branch}.lock') if (root / '.git' / r).exists()), None): return f'Git lock present ({bad_r})'
    if status := _git(dest, 'status', '--porcelain=v1', '-z', '--untracked-files=all', '--ignored=matching', '--ignore-submodules=none', ok=True):
        return f"working tree not empty ({next((t[3:] for t in status.split(chr(0)) if len(t) >= 4), 'unknown')})"
    if bad_v := next((e for e in _git(dest, 'ls-files', '-v', '-z', ok=True).split('\0') if e and (len(e) < 3 or e[1] != ' ' or e[0] != 'H')), None): return f'hidden index flag ({bad_v[:2].strip()}): {bad_v[2:]}'
    if (dest / '.gitmodules').exists() or any(e.startswith('160000 ') for e in _git(dest, 'ls-files', '--stage', '-z', ok=True).split('\0') if e): return 'submodule present'
    return None

def _is_ended_coordinator(row: dict[str, Any], dest: pathlib.Path, pres: list[dict], cwd_map: dict) -> bool:
    import om_admin_fam_pod as afp, om_coordinator_launch as launch, om_roles_thin as rt
    tid, lid, handle = row.get('tabId'), row.get('leafId'), row['handle']
    if (not {'ptyId', 'incarnationId', 'writable', 'verdict'}.issubset(row) or not afp.is_processless_disconnected_terminal(row)
            or row.get('verdict') != 'exited' or row.get('writable') is not False or not isinstance(tid, str) or not tid
            or not isinstance(lid, str) or not lid or not _same_path(row.get('worktreePath'), dest)
            or any(p.get('pane') == f'{tid}:{lid}' for p in cwd_map.get(handle, ()))): return False
    in_pres = any(x.get('role') == 'coordinator' and _same_path(x.get('worktree'), dest) and x.get('terminal') == handle for x in pres)
    try:
        if not (sp := launch.coordinator_status_path(str(dest), handle)).exists(): return in_pres
        rec = rt.read_status_file(sp)
        t = rec.get('terminal') or {} if launch._valid_coordinator_record(rec) else {}
        return t.get('handle') == handle and _same_path(t.get('worktreePath'), dest) and t.get('tabId') == tid and t.get('leafId') == lid
    except Exception: return False  # noqa: BLE001

def _inspect_orca(dest: pathlib.Path, pres: list[dict], *, allow_tabs: set[str] | None = None, collect_tabs: list[dict[str, Any]] | None = None) -> str | None:
    import om_admin_fam_pod as afp, om_orca_names as onames, om_orca_status_prune as prune, om_start_ready as sr
    rep = _orca('terminal', 'list', '--environment', 'local', '--limit', str(onames.ORCA_SNAPSHOT_LIMIT))
    terms, runtime_id = rep.get('result'), afp._reply_runtime(rep)
    rows = terms.get('terminals') if isinstance(terms, dict) else None
    if (not isinstance(rows, list) or type(terms.get('totalCount')) is not int or terms.get('truncated') is not False
            or not sr._valid_inventory_paging(terms, rows) or not afp.complete_local_scope(terms.get('hostScope') or {})
            or any(not isinstance(r, dict) or not isinstance(r.get('handle'), str) or not r['handle'] for r in rows) or len({r['handle'] for r in rows}) != len(rows)):
        raise ReadError('Orca terminal list is incomplete, malformed or has duplicate handles.')
    cwd_map = _state('terminal-cwds').get('terminals')
    if not isinstance(cwd_map, dict) or any(not isinstance(h, str) or not isinstance(ps, list) or any(not isinstance(i, dict) or not isinstance(i.get('cwd'), str) or not i['cwd'].startswith('/') for i in ps) for h, ps in cwd_map.items()):
        raise ReadError('Orca terminal process cwds malformed.')
    try: saved = prune.owner_saved_panes()
    except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc: raise ReadError(f'Orca saved layout unreadable: {exc}') from None
    tab_counts, skip_handles = collections.Counter(r['tabId'] for r in rows if isinstance(r.get('tabId'), str) and r['tabId']), set()
    for r in rows:
        if r.get('executionHostId') not in (None, 'local'): continue
        in_wt, in_cwd, in_live = _hit(r.get('worktreePath'), dest), _hit(r.get('cwd'), dest), any(wt._path_matches(p['cwd'], dest) for p in cwd_map.get(r['handle'], ()))
        if not (in_wt or in_cwd or in_live): continue
        if in_live or not in_wt: return f"live or foreign Orca terminal {r['handle']}"
        if not _is_ended_coordinator(r, dest, pres, cwd_map): return f"live or unverified Orca terminal {r['handle']}"
        if allow_tabs is not None and r['tabId'] not in allow_tabs: return f"late or unexpected Orca tab {r['tabId']}"
        if tab_counts[r['tabId']] != 1: return f"multi-pane Orca tab {r['tabId']}"
        if pane_err := prune.saved_single_pane(saved, terms, r): return f"Orca tab {r['tabId']}: {pane_err}"
        if collect_tabs is not None:
            if not runtime_id or not isinstance(r.get('worktreeId'), str) or not r['worktreeId']: return f"Orca tab {r['tabId']}: missing runtimeId or worktreeId"
            collect_tabs.append({'handle': r['handle'], 'tabId': r['tabId'], 'leafId': r['leafId'], 'worktreeId': r['worktreeId'], 'worktreePath': r['worktreePath'], 'runtimeId': runtime_id})
        skip_handles.add(r['handle'])
    skip_tabs = {r['tabId'] for r in rows if r['handle'] in skip_handles}
    if any(tid not in skip_tabs and _hit(wt_id.partition('::')[2].split('::workspace:', 1)[0], dest) for tid, (wt_id, _ls) in saved['tabs'].items()): return 'saved Orca tab on folder without matching ended coordinator'
    kept = [r for r in rows if r['handle'] not in skip_handles]
    trimmed = {'terminals': kept, 'totalCount': len(kept), 'truncated': False, 'hostScope': terms['hostScope']}
    try: wt.assert_not_in_use(dest, pod_runner=_pod_all, orca_runner=lambda: trimmed, cwd_runner=lambda: cwd_map, agent_runner=lambda: _orca('agent', 'list', '--environment', 'local').get('result'))
    except ValueError as exc:
        if ' is still in use by ' in (msg := str(exc)) and ' Also: ' not in msg: return msg.split(' is still in use by ', 1)[1].split('. ', 1)[0]
        raise ReadError(msg) from None
    return None

def _snapshot(repo: str, root: pathlib.Path, wt_rows: list[dict[str, Any]]) -> dict[str, Any]:
    slug, roles, pres_d = _origin_slug(root), _state('role-reservations', repo), _state('presentation', repo)
    if not isinstance(roles.get('roles'), dict) or not isinstance(roles.get('branches'), dict) or not isinstance(pres_d.get('records'), list): raise ReadError('Role or presentation state malformed.')
    try:
        uid = c.uidgid()[0] if os.geteuid() == 0 else os.geteuid()
        pod_logs, probs = pod_reads.read_all_objective_logs(pod_reads.pod_objectives_home(home=c.HOME, env={}), owner_uid=uid)
    except (pod_reads.Problem, KeyError, OSError, ValueError) as exc: raise ReadError(f'Pod objective logs unreadable: {exc}') from None
    if probs: raise ReadError(f"Pod objective logs have problems ({probs[0].get('code', 'unreadable')}).")
    alt_pod, open_pod = (os.geteuid() != 0 and wt._caller_alt_pod_env() is not None), []
    try:
        for row in pod_reads.objectives(*_pod_all(wt._canonical_pod_env())):
            if row.problem is not None: raise ReadError(f'Pod objective {row.objective} unreadable: {row.problem}')
            open_pod.append(row)
    except (pod_reads.Problem, ValueError, TypeError) as exc: raise ReadError(f'Pod status unreadable: {exc}') from None
    repo_meta = _gh(f'repos/{slug}', paginate=False)
    gh_def = repo_meta.get('default_branch') if isinstance(repo_meta, dict) else None
    if not isinstance(gh_def, str) or not gh_def: raise ReadError('GitHub repository default branch unreadable.')
    rc_d, out_d, _ = _git(root, 'symbolic-ref', '--quiet', '--short', 'refs/remotes/origin/HEAD')
    if rc_d not in (0, 1): raise ReadError('git symbolic-ref origin/HEAD failed.')
    default_br = gh_def if (rc_d == 1 or out_d.strip() == f'origin/{gh_def}') else None
    pr_rows = _gh(f'repos/{slug}/pulls?state=open&per_page=100', paginate=True)
    if any(not isinstance(p, dict) or type(p.get('number')) is not int or p.get('state') != 'open' or not isinstance(p.get('head'), dict) or not isinstance(p.get('base'), dict) or not isinstance(p['head'].get('ref'), str) or not p['head']['ref'] or not isinstance(p['base'].get('ref'), str) or not p['base']['ref'] for p in pr_rows):
        raise ReadError('Open PR list malformed.')
    open_h, open_b = {p['head']['ref']: p['number'] for p in pr_rows}, {p['base']['ref']: p['number'] for p in pr_rows}
    integ_br = _canonical_target(root, repo, wt_rows, roles, default_br, open_h)
    return {'slug': slug, 'default_br': default_br, 'integ_br': integ_br, 'alt_pod': alt_pod, 'roles': roles, 'pres': pres_d['records'], 'pod_logs': pod_logs, 'open_pod': open_pod, 'wt_rows': wt_rows, 'open_h': open_h, 'open_b': open_b}

def _canonical_target(root: pathlib.Path, rn: str, wt_rows: list[dict[str, Any]], roles: dict[str, Any], default_br: str | None, open_h: dict[str, int]) -> str | None:
    import om_coordinator_launch as launch
    rc, out, err = _git(root, 'symbolic-ref', '--quiet', '--short', 'HEAD')
    if rc != 0 or err.strip() or not (cur := out.strip()) or cur.startswith(('om/', *_PROTECTED)) or cur in roles['branches'] or launch.is_reserved_role_branch(cur): return None
    (rc_r, rem, _), (rc_m, mrg, _) = _git(root, 'config', '--get', f'branch.{cur}.remote'), _git(root, 'config', '--get', f'branch.{cur}.merge')
    if rc_r != 0 or rem.strip() != 'origin' or rc_m != 0 or not mrg.strip().startswith('refs/heads/'): return None
    integ = mrg.strip().removeprefix('refs/heads/')
    if not integ or integ == default_br or integ.startswith(('om/', '-')) or '\0' in integ or any(p in ('', '.', '..') for p in integ.split('/')) or _protected_branch(integ, roles, default_br) or integ in open_h or any(pathlib.Path(r['worktree']) != root and pathlib.Path(r['worktree']).parent == c.HOME / 'worktrees' / rn and str(r.get('branch', '')).removeprefix('refs/heads/') == integ for r in wt_rows): return None
    return integ
def _reflog_proves_own_commit(root: pathlib.Path, br: str, sha: str) -> str | None:
    if not br or br.startswith('-') or '\0' in br or any(p in ('', '.', '..') for p in br.split('/')): return 'no Pod objective: invalid branch name'
    lp = root / '.git/logs/refs/heads' / br
    try:
        if (dfd := pod_reads._open_dir_no_follow(lp.parent)) is None: return 'no Pod objective: branch reflog missing'
        try: fd = os.open(lp.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dfd)
        finally: os.close(dfd)
        with os.fdopen(fd, 'rb') as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode): return 'no Pod objective: branch reflog unreadable'
            raw = f.read(1024 * 1024 + 1)
    except FileNotFoundError: return 'no Pod objective: branch reflog missing'
    except (pod_reads.Problem, OSError): return 'no Pod objective: branch reflog unreadable'
    if not raw or len(raw) > 1024 * 1024: return 'no Pod objective: branch reflog empty or too large'
    try: raw_lines = [l for l in raw.decode('utf-8').splitlines() if l]
    except UnicodeDecodeError: return 'no Pod objective: branch reflog unreadable'
    entries = [(p[0], p[1], m) for l in raw_lines for h, sep, m in (l.partition('\t'),) for p in (h.split(),) if sep and len(p) >= 2 and OID_RE.fullmatch(p[0]) and OID_RE.fullmatch(p[1])]
    if len(entries) != len(raw_lines): return 'no Pod objective: branch reflog malformed'
    if not entries or entries[0][0] != '0' * len(sha) or not entries[0][2].startswith('branch: Created') or any(entries[i][0] != entries[i - 1][1] for i in range(1, len(entries))): return 'no Pod objective: branch reflog shortened or expired'
    if entries[0][1] == sha: return 'no Pod objective: HEAD matches branch creation commit'
    ln, lm = entries[-1][1], entries[-1][2]
    return None if (ln == sha and (lm.startswith(('commit:', 'commit (amend):', 'commit (merge):', 'commit (initial):')) or (lm.startswith('merge ') and ': Merge made by ' in lm))) else 'no Pod objective: HEAD not reached by own commit'
def _untouched_24h(dest: pathlib.Path, gd: pathlib.Path) -> str | None:
    cutoff, stack, seen = time.time() - 86400.0, [dest], 0
    try:
        mtimes = [dest.lstat().st_mtime, (dest / '.git').lstat().st_mtime, gd.lstat().st_mtime, *((gd / rel).lstat().st_mtime for rel in ('HEAD', 'index', 'logs/HEAD') if os.path.lexists(gd / rel))]
        while stack:
            with os.scandir(stack.pop()) as it:
                for de in it:
                    if de.name == '.git': continue
                    if (seen := seen + 1) > 20000: return 'unclear: worktree too large for 24h age check'
                    st = de.stat(follow_symlinks=False); mtimes.append(st.st_mtime)
                    if stat.S_ISDIR(st.st_mode): stack.append(pathlib.Path(de.path))
    except OSError as exc: raise ReadError(f'Cannot inspect mtimes for {dest.name}: {exc}') from None
    return 'no Pod objective: folder touched within 24 hours' if any(m > cutoff for m in mtimes) else None
def _gh_opt(endpoint: str, *, allow_404: bool) -> dict[str, Any] | None:
    rc, out, err = _run(['gh', 'api', '--hostname', 'github.com', endpoint])
    try: data = pod_reads.loads(out) if out.strip() else None
    except (ValueError, RecursionError): data = None
    if rc != 0:
        if allow_404 and ('HTTP 404' in err or '404 Not Found' in err or (isinstance(data, dict) and str(data.get('status')) == '404')): return None
        raise ReadError(f'GitHub API {endpoint} failed (exit {rc}).')
    if not isinstance(data, dict): raise ReadError(f'GitHub API {endpoint} malformed.')
    return data
def _evaluate_no_pod(root: pathlib.Path, dest: pathlib.Path, br: str, sha: str, wt_row: dict, snap: dict, entry: dict[str, Any], same_repo, *, allow_tabs: set[str] | None, expected_id: tuple[int, int] | None, meta: dict[str, Any] | None) -> tuple[dict[str, Any], str | None]:
    stay = lambda m: ({**entry, 'reason': m}, None)
    if blk := (next((r.objective for r in snap['open_pod'] if _hit(r.worktree, dest) or (same_repo(r.repository) and br in (r.branch, r.target))), None) or next((l.get('objective') for l in snap['pod_logs'] if l.get('state') == 'open' and same_repo(l.get('repository')) and (br in (l.get('branch'), l.get('target')) or any(_hit(p, dest) for p in _claim_paths(l)))), None)): return stay(f'open Pod objective {blk}')
    try:
        if wt_row.get('locked'): return stay(f"Git worktree locked ({wt_row['locked'] if isinstance(wt_row['locked'], str) else 'locked'})")
        tabs, lm = ([] if meta is not None else None), {}
        if holder := _inspect_orca(dest, snap['pres'], allow_tabs=allow_tabs, collect_tabs=tabs): return stay(holder)
        if reason := (_local_check(root, dest, sha, br, expected_id=expected_id, out=lm) or _reflog_proves_own_commit(root, br, sha) or _untouched_24h(dest, lm['gd'])): return stay(reason)
        if snap.get('target_shas_err'): raise ReadError(snap['target_shas_err'])
        if 'target_shas' not in snap:
            built: dict[str, str] = {}
            try:
                for t_br, opt in ((snap['default_br'], False), *([(snap['integ_br'], True)] if snap.get('integ_br') else [])):
                    if (ref := _gh_opt(f"repos/{snap['slug']}/git/ref/heads/{urllib.parse.quote(t_br, safe='/')}", allow_404=opt)) is None: continue
                    obj = ref.get('object') if ref.get('ref') == f'refs/heads/{t_br}' and isinstance(ref.get('object'), dict) else None
                    if not obj or obj.get('type') != 'commit' or not isinstance(obj.get('sha'), str) or not OID_RE.fullmatch(obj['sha']): raise ReadError(f'GitHub ref {t_br} malformed.')
                    built[t_br] = obj['sha']
            except ReadError as exc: snap['target_shas_err'] = str(exc); raise
            snap['target_shas'] = built
        for t_br, t_sha in snap['target_shas'].items():
            if (cmp_d := _gh_opt(f"repos/{snap['slug']}/compare/{t_sha}...{sha}", allow_404=True)) is None: continue
            if not isinstance(cmp_d.get('status'), str): raise ReadError('GitHub compare response malformed.')
            if cmp_d['status'] in ('identical', 'behind'):
                if meta is not None: meta.update(id=lm['id'], gd=lm['gd'], tabs=tabs, target=t_br)
                return {**entry, 'target': t_br, 'status': 'can_go'}, None
        return stay('no Pod objective: HEAD not contained in live GitHub target branch')
    except (ReadError, ValueError, OSError, subprocess.SubprocessError) as exc: return {**entry, 'reason': str(exc)}, f'worktree:{dest.name}: {exc}'

def _evaluate(root: pathlib.Path, dest: pathlib.Path, wt_row: dict, snap: dict, *, allow_tabs: set[str] | None = None, expected_id: tuple[int, int] | None = None, meta: dict[str, Any] | None = None) -> tuple[dict[str, Any], str | None]:
    br, sha, slug_key = str(wt_row.get('branch', '')).removeprefix('refs/heads/') or None, wt_row['HEAD'], pod_reads.key(snap['slug']).lower()
    entry: dict[str, Any] = {'folder': dest.name, 'job': None, 'branch': br, 'commit': sha, 'pr': None, 'merge_commit': None, 'status': 'stays', 'reason': ''}
    stay, same_repo = (lambda m: ({**entry, 'reason': m}, None)), (lambda v: bool(v) and pod_reads.key(str(v)).lower() == slug_key)
    wt_logs = [l for l in snap['pod_logs'] if any(_hit(p, dest) for p in _claim_paths(l))]
    opened_map = [(l, _parse_utc(l.get('opened'))) for l in wt_logs]
    top = None
    if wt_logs and all(dt is not None for _, dt in opened_map):
        tops = [l for l, dt in opened_map if dt == max(d for _, d in opened_map if d is not None)]
        if len(tops) == 1: top = tops[0]
    entry['job'] = top.get('objective') if top is not None else (wt_logs[0].get('objective') if len(wt_logs) == 1 else None)
    if snap['alt_pod']: return stay('unclear: alternate Pod state home is configured')
    if snap['default_br'] is None: return stay('unclear: repository default branch could not be verified')
    if not br: return stay('detached HEAD (no branch)')
    if _protected_branch(br, snap['roles'], snap['default_br'], snap.get('integ_br')): return stay(f'protected or default branch ({br})')
    if br in snap['open_h'] or br in snap['open_b']: return stay(f"open PR #{snap['open_h'].get(br) or snap['open_b'].get(br)} uses branch")
    if not wt_logs: return _evaluate_no_pod(root, dest, br, sha, wt_row, snap, entry, same_repo, allow_tabs=allow_tabs, expected_id=expected_id, meta=meta)
    if any(l.get('state') == 'open' for l in wt_logs): return stay('Pod objective still open')
    if any(dt is None for _, dt in opened_map): return stay('unclear: missing or invalid Pod objective creation timestamp')
    if top is None: return stay('unclear: ambiguous Pod objective creation order')
    if not _same_path(top.get('worktree'), dest): return stay('folder is not primary worktree of latest Pod objective')
    if top.get('state') != 'closed' or top.get('dropped') is not False or top.get('seat') or top.get('delivery') == 'none' or not same_repo(top.get('repository')) or top.get('branch') != br or not top.get('merges') or top.get('pending_merge_prs'):
        return stay('Pod objective not ended by delivery')
    prs = {p for p in (top.get('pr'), *(m.get('pr') for m in top['merges'])) if type(p) is int}
    heads = {m.get('head') for m in top['merges'] if isinstance(m.get('head'), str) and OID_RE.fullmatch(m['head'])}
    targets = {t for t in (top.get('target'), *(m.get('target') for m in top['merges'])) if isinstance(t, str) and t}
    if len(prs) != 1 or heads != {sha} or len(targets) != 1 or any(not (isinstance(m.get('head'), str) and m['head'] == sha and isinstance(m.get('target'), str) and m['target']) for m in top['merges']):
        return stay('unclear: incomplete or conflicting Pod merge evidence')
    entry['pr'], target_br = (pr_num := next(iter(prs))), next(iter(targets))
    if _protected_branch(br, snap['roles'], snap['default_br'], target_br): return stay(f'branch matches declared target ({br})')
    blk = (next((r.objective for r in snap['open_pod'] if _hit(r.worktree, dest) or (same_repo(r.repository) and (br in (r.branch, r.target) or r.pr == pr_num))), None)
           or next((l.get('objective') for l in snap['pod_logs'] if l.get('state') == 'open' and same_repo(l.get('repository'))
                    and (br in (l.get('branch'), l.get('target')) or pr_num in _log_prs(l) or any(_hit(p, dest) for p in _claim_paths(l)))), None))
    if blk: return stay(f'open Pod objective {blk}')
    other_wts = [pathlib.Path(r['worktree']) for r in snap['wt_rows'] if not _same_path(r['worktree'], dest)]
    if any(same_repo(l.get('repository')) and (l.get('objective') == entry['job'] or pr_num in _log_prs(l))
           and any(_hit(p, ow) for p in _claim_paths(l) for ow in other_wts) for l in snap['pod_logs']):
        return stay(f'another worktree also belongs to PR #{pr_num}')
    try:
        pr = _gh(f"repos/{snap['slug']}/pulls/{pr_num}", paginate=False)
        if not isinstance(pr, dict) or pr.get('number') != pr_num or pr.get('state') not in ('open', 'closed') or not isinstance(pr.get('head'), dict) or not isinstance(pr.get('base'), dict) or not OID_RE.fullmatch(str(pr['head'].get('sha', ''))) or not isinstance(pr['base'].get('ref'), str) or not pr['base']['ref'] or 'merged_at' not in pr:
            raise ReadError(f'Pull request #{pr_num} response malformed.')
        if pr['state'] != 'closed' or _parse_utc(pr['merged_at']) is None: return stay(f'PR #{pr_num} is not merged')
        if pr['base']['ref'] != target_br: return stay(f"unclear: PR #{pr_num} base ({pr['base']['ref']}) differs from target ({target_br})")
        if pr['head']['sha'] != sha: return stay(f'PR #{pr_num} head differs from folder HEAD ({sha[:12]})')
        mc = pr.get('merge_commit_sha') or next((m.get('merge_commit') for m in top['merges'] if m.get('merge_commit')), None)
        entry['merge_commit'] = mc if isinstance(mc, str) and OID_RE.fullmatch(mc) else None
        if wt_row.get('locked'): return stay(f"Git worktree locked ({wt_row['locked'] if isinstance(wt_row['locked'], str) else 'locked'})")
        tabs: list[dict[str, Any]] | None = [] if meta is not None else None
        if holder := _inspect_orca(dest, snap['pres'], allow_tabs=allow_tabs, collect_tabs=tabs): return stay(holder)
        if reason := _local_check(root, dest, sha, br, expected_id=expected_id, out=meta): return stay(reason)
        if meta is not None: meta.update(tabs=tabs, target=target_br)
        return {**entry, 'target': target_br, 'status': 'can_go'}, None
    except (ReadError, ValueError, OSError, subprocess.SubprocessError) as exc:
        return {**entry, 'reason': str(exc)}, f'worktree:{dest.name}: {exc}'

def list_cleanup(*, projects: list[str] | None = None) -> dict[str, Any]:
    import om_coordinator_launch as launch
    res: dict[str, Any] = {'mode': 'list', 'projects': {}}
    for repo in (list(c.config()['repos']) if projects is None else list(projects)):
        rep: dict[str, Any] = {'project': repo, 'items': [], 'errors': []}
        res['projects'][repo] = rep
        try:
            rn, root = wt.registered(repo), wt.roots(wt.registered(repo))[0]
            if not root.is_dir(): continue
            wt_rows = _worktrees(root)
        except (ReadError, ValueError, OSError, subprocess.SubprocessError) as exc:
            rep['errors'].append(str(exc))
            continue
        task_rows = []
        for row in wt_rows:
            dest, br = pathlib.Path(row['worktree']), str(row.get('branch', '')).removeprefix('refs/heads/') or None
            if dest == root or dest.parent != c.HOME / 'worktrees' / rn or dest.name in ('lead', 'director', 'analysts') or launch.reserved_role_worktree_reason(dest, branch=br, worktrees_root=c.HOME / 'worktrees'): continue
            task_rows.append((dest, br, row))
        try: snap = _snapshot(rn, root, wt_rows)
        except (ReadError, ValueError, OSError, subprocess.SubprocessError) as exc:
            rep['errors'].append(str(exc))
            rep['items'].extend({'folder': d.name, 'job': None, 'branch': b, 'commit': r['HEAD'], 'pr': None, 'merge_commit': None, 'status': 'stays', 'reason': str(exc)} for d, b, r in task_rows)
            continue
        for dest, br, row in task_rows:
            if str(dest) in snap['roles']['roles']: continue
            item, err = _evaluate(root, dest, row, snap)
            rep['items'].append(item)
            if err: rep['errors'].append(err)
    return res

def hourly_round(*, round_path: pathlib.Path | None = None, now: float | None = None, write_round: bool = True) -> dict[str, Any]:
    rep = list_cleanup()
    if write_round:
        rp = c.TASK_CLEANUP_ROUND if round_path is None else pathlib.Path(round_path)
        if rp.parent.is_symlink() or rp.is_symlink(): raise ReadError('Refusing symlink for cleanup round file.')
        c.atomic(rp, json.dumps({'at': time.time() if now is None else float(now), **rep}, sort_keys=True), 0o600)
    return rep

def _format_text(report: dict[str, Any]) -> str:
    lines: list[str] = []
    for repo, d in report['projects'].items():
        lines.append(f'Finished-job cleanup (list): {repo}')
        for it in d['items']:
            job, mc = (f" job={it['job']}" if it['job'] else ''), (f" merge={it['merge_commit'][:12]}" if it['merge_commit'] else f" head={it['commit'][:12]}")
            tgt = f" (target={it['target']})" if it['status'] == 'can_go' and it.get('target') else ''
            lines.append(f"  {it['folder']}{job}{mc} -> {'finished: can go' + tgt if it['status'] == 'can_go' else 'stays: ' + it['reason']}")
        lines.extend(f'  error: {e}' for e in d['errors'])
        if not d['items'] and not d['errors']: lines.append('  no task folders.')
    return '\n'.join(lines)

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog='omctl tasks clean', description=__doc__.splitlines()[0])
    ap.add_argument('project', nargs='?', help='Registered repository')
    ap.add_argument('--json', action='store_true', dest='as_json')
    args = ap.parse_args(sys.argv[1:] if argv is None else argv)
    c.require_host(c.DEV_HOST, root=False)
    c.require_owner('omctl tasks clean')
    rep = list_cleanup(projects=[wt.registered(args.project)] if args.project else None)
    print(json.dumps(rep, sort_keys=True) if args.as_json else _format_text(rep))
    return 1 if any(d['errors'] for d in rep['projects'].values()) else 0

if __name__ == '__main__':
    try: sys.exit(main())
    except (ReadError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
