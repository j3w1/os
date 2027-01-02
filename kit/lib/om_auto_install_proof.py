"""Privilege-separated Pod deep-review proof reader for unattended installs (#169 C1a).

OS never imports `pod` directly: root verifies `/usr/local/lib/om/lib/pod` is root-owned
and not group/world-writable, then runs an isolated child under `om_core.as_owner` that
calls installed Pod and returns one bounded JSON object. Any error or mismatch -> None.
"""
from __future__ import annotations
import json, os, pathlib, pwd, re, stat, subprocess
import om_core as c

INSTALLED_LIB, MAX_OUTPUT, TIMEOUT = '/usr/local/lib/om/lib', 256 * 1024, 30
HEX40, MODE_BLOB = re.compile(r'\A[0-9a-f]{40}\Z'), re.compile(r'\A[0-7]{6} [0-9a-f]{40}\Z')
_KEYS = frozenset({'installed_commit', 'target_commit', 'covered', 'uncovered', 'waived_or_words', 'problems'})
_CHILD_PROGRAM = """
import json, os, pathlib, subprocess, sys
sys.path.insert(0, sys.argv[1])
from pod import gitio, log, paths, proof
from pod.errors import PodError
def git(repo, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    return subprocess.run(['/usr/bin/git', '--no-replace-objects', *args], cwd=repo, env=env,
                          check=True, capture_output=True, text=True, timeout=15).stdout
def inspect_chain(cwd, repo_slug, state, review_n, path, blob, target, trees, visited):
    locs = {r['n']: proof.finding_paths(cwd, r, trees=trees) for r in state.of('review')}
    rows = proof.findings(cwd, state, target, trees=trees)
    for row in rows:
        if row['open'] and row.get('required'):
            if not row.get('path') or locs[row['review']].get(row['path']) in (None, path): return False, False, False
    waived_ids = {f.get('finding') for f in state.of('waiver')}
    waiver = any(row.get('id') in waived_ids and (not row.get('path') or locs[row['review']].get(row['path']) in (None, path)) for row in rows)
    review = next((r for r in state.of('review') if r.get('n') == review_n), None)
    if review and review.get('carried'):
        other = proof._carried_objective_id(review['carried'])
        if not other or other in visited: return False, False, False
        try: src = proof.fold(log.read(log.path(repo_slug, other)))
        except (OSError, PodError, ValueError, KeyError, TypeError): return False, False, False
        scov = proof._covered(cwd, src, target, {path: blob}, None, trees, visited | {other})
        if path not in scov: return False, False, False
        ok, sw, swo = inspect_chain(cwd, repo_slug, src, scov[path], path, blob, target, trees, visited | {other})
        return ok, waiver or sw, swo
    asg = state.assignments.get((review or {}).get('reviewer') or '') or {}
    return True, waiver, asg.get('explicit_route') is True and (asg.get('review_exception') or {}).get('kind') == 'words'
repo, installed, target, protected = pathlib.Path(sys.argv[2]), sys.argv[3], sys.argv[4], json.loads(sys.argv[5])
obj_dir = paths.objectives_home() / 'j3w1--os'
try:
    repo_slug, _ = gitio.repository(repo)
    for rev in (installed, target): git(repo, 'cat-file', '-e', rev + '^{commit}')
    git(repo, 'merge-base', '--is-ancestor', installed, target)
    range_commits = set(git(repo, 'rev-list', f'{installed}..{target}').splitlines())
    target_blobs = gitio.blobs(repo, target, protected) if protected else {}
except (OSError, subprocess.SubprocessError, PodError): sys.exit(1)
by_merge, problems = {}, [] if obj_dir.is_dir() else ['Pod objective log directory is missing']
for entry in sorted(obj_dir.glob('*.jsonl')) if obj_dir.is_dir() else ():
    try:
        state = proof.fold(log.read(entry))
        merges = [(eff.get('outcome') or {}).get('merge_commit') for eff in state.merges() if state.merged(eff)]
    except (OSError, PodError, ValueError, KeyError, TypeError) as exc:
        problems.append(f'Unreadable objective log {entry.name}: {exc}'); continue
    for mc in merges:
        if mc in range_commits:
            if mc in by_merge and by_merge[mc] is not state:
                by_merge[mc] = None; problems.append(f'Duplicate Pod objectives claim merge commit {mc[:12]}')
            else: by_merge[mc] = state
covered, uncovered, waived_or_words, trees = {}, {}, {}, {}
for path in sorted(set(protected)):
    blob = target_blobs.get(path)
    if not isinstance(blob, str): sys.exit(1)
    last = git(repo, 'log', '-n', '1', '--format=%H', f'{installed}..{target}', '--', path).strip()
    state = by_merge.get(last)
    if not last or state is None:
        uncovered[path] = blob
        problems.append(f'{path}: merge commit {(last or "unknown")[:12]} has no delivered Pod objective'); continue
    merge_blob = gitio.blobs(repo, last, [path]).get(path)
    if merge_blob != blob:
        uncovered[path] = blob
        problems.append(f'{path}: target content differs from merge commit {last[:12]}'); continue
    cov = proof._covered(repo, state, last, {path: blob}, None, trees, frozenset({state.id}))
    ok, waiver, words = inspect_chain(repo, repo_slug, state, cov[path], path, blob, last, trees, frozenset({state.id})) if path in cov else (False, False, False)
    if ok:
        covered[path] = blob
        if waiver or words: waived_or_words[path] = 'waiver+words' if waiver and words else 'waiver' if waiver else 'words'
    else: uncovered[path] = blob
sys.stdout.write(json.dumps({'installed_commit': installed, 'target_commit': target,
    'covered': covered, 'uncovered': uncovered, 'waived_or_words': waived_or_words, 'problems': problems}, sort_keys=True))
"""

def _hex40(v) -> bool: return isinstance(v, str) and bool(HEX40.fullmatch(v))
def _blob_map(v) -> bool: return isinstance(v, dict) and all(isinstance(k, str) and bool(k.strip()) and isinstance(b, str) and bool(MODE_BLOB.fullmatch(b)) for k, b in v.items())
def _raise(exc): raise exc

def _no_dups(pairs):
    out = {}
    for k, v in pairs:
        if k in out: raise ValueError('duplicate key')
        out[k] = v
    return out

def _pod_tree_trusted(lib_dir: pathlib.Path, expected_uid: int = 0) -> bool:
    if not lib_dir.is_absolute(): return False
    pod_dir = lib_dir / 'pod'
    try:
        for base in (lib_dir, pod_dir):
            st = base.lstat()
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != expected_uid or (st.st_mode & 0o022): return False
        for root, dirs, files in os.walk(pod_dir, followlinks=False, onerror=_raise):
            for name in (*dirs, *files):
                st = (pathlib.Path(root) / name).lstat()
                if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)) or st.st_uid != expected_uid or (st.st_mode & 0o022): return False
    except OSError: return False
    return True

def validate_proof(data, installed: str, target: str, protected_files) -> dict | None:
    if not isinstance(data, dict) or set(data) != _KEYS or data['installed_commit'] != installed or data['target_commit'] != target: return None
    cov, uncov, waived, probs = data['covered'], data['uncovered'], data['waived_or_words'], data['problems']
    wanted = set(protected_files)
    if (not (_blob_map(cov) and _blob_map(uncov) and isinstance(waived, dict) and isinstance(probs, list))
            or (set(cov) | set(uncov)) != wanted or (set(cov) & set(uncov))
            or not all(k in cov and v in ('waiver', 'words', 'waiver+words') for k, v in waived.items())
            or not all(isinstance(item, str) for item in probs)): return None
    return data

def read_deep_review_proof(repo, installed: str, target: str, protected_files, *, runner=None,
                           lib_dir: str = INSTALLED_LIB, expected_uid: int = 0, env: dict | None = None,
                           timeout: float | None = None) -> dict | None:
    if (not _hex40(installed) or not _hex40(target) or not isinstance(protected_files, (list, tuple, set, frozenset))
            or not all(isinstance(p, str) and bool(p.strip()) for p in protected_files)
            or not _pod_tree_trusted(pathlib.Path(lib_dir), expected_uid)): return None
    eff_timeout = TIMEOUT if timeout is None else timeout
    if type(eff_timeout) not in (int, float) or not (0 < eff_timeout <= TIMEOUT):
        if type(eff_timeout) not in (int, float) or eff_timeout <= 0 or eff_timeout != eff_timeout:
            return None
        eff_timeout = TIMEOUT
    wanted = sorted(set(protected_files))
    if env is None:
        try: home = pwd.getpwnam(c.OWNER).pw_dir
        except KeyError: return None
        child_env = {'PATH': '/usr/bin:/bin', 'HOME': home, 'LANG': 'C.UTF-8', 'LC_ALL': 'C.UTF-8'}
    else: child_env = dict(env)
    args = ['/usr/bin/python3', '-I', '-B', '-c', _CHILD_PROGRAM, str(lib_dir), str(repo), installed, target, json.dumps(wanted)]
    try: done = (subprocess.run if runner is None else runner)(
        c.as_owner(args), cwd='/', env=child_env, stdin=subprocess.DEVNULL, capture_output=True, timeout=eff_timeout)
    except (OSError, subprocess.SubprocessError): return None
    if done.returncode != 0 or not done.stdout or len(done.stdout) > MAX_OUTPUT: return None
    try: return validate_proof(json.loads(done.stdout.decode('utf-8'), object_pairs_hook=_no_dups), installed, target, wanted)
    except (UnicodeDecodeError, ValueError, RecursionError): return None
