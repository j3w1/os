"""Privilege-separated Pod deep-review proof reader for unattended installs (#169 C1a).

Root runs this module under `om_core.as_owner` using `/usr/local/lib/om/lib` and strictly
validates the bounded JSON reply. Any error, mismatch or missing file returns None.
"""
from __future__ import annotations

import json, os, pathlib, re, subprocess, sys
import om_core as c

INSTALLED_LIB, MAX_OUTPUT, TIMEOUT, REPO_ID = '/usr/local/lib/om/lib', 256 * 1024, 30, 'j3w1--os'
HEX40 = re.compile(r'\A[0-9a-f]{40}\Z')
_KEYS = frozenset({'installed_commit', 'target_commit', 'covered', 'uncovered', 'waived_or_words', 'problems'})

def _hex40(v) -> bool: return isinstance(v, str) and bool(HEX40.fullmatch(v))
def _blob_map(v) -> bool: return isinstance(v, dict) and all(isinstance(k, str) and bool(k.strip()) and _hex40(b) for k, b in v.items())

def _no_dups(pairs):
    out = {}
    for k, v in pairs:
        if k in out: raise ValueError('duplicate key')
        out[k] = v
    return out

def validate_proof(data, installed: str, target: str, protected_files) -> dict | None:
    if not isinstance(data, dict) or set(data) != _KEYS or data['installed_commit'] != installed or data['target_commit'] != target:
        return None
    cov, uncov, waived, probs = data['covered'], data['uncovered'], data['waived_or_words'], data['problems']
    wanted = set(protected_files)
    if (not (_blob_map(cov) and _blob_map(uncov) and isinstance(waived, dict) and isinstance(probs, list))
            or (set(cov) | set(uncov)) != wanted or (set(cov) & set(uncov))
            or not all(k in cov and v in ('waiver', 'words', 'waiver+words') for k, v in waived.items())
            or not all(isinstance(item, str) for item in probs)):
        return None
    return data

def read_deep_review_proof(repo, installed: str, target: str, protected_files, *,
                           runner=None, lib_dir: str = INSTALLED_LIB) -> dict | None:
    if (not _hex40(installed) or not _hex40(target) or not isinstance(protected_files, (list, tuple, set, frozenset))
            or not all(isinstance(p, str) and bool(p.strip()) for p in protected_files)):
        return None
    wanted = sorted(set(protected_files))
    code = f'import sys; sys.path.insert(0, {lib_dir!r}); import om_auto_install_proof as p; sys.exit(p._child_main())'
    cmd = c.as_owner(['/usr/bin/python3', '-IB', '-c', code, str(repo), installed, target, json.dumps(wanted)])
    try:
        done = (subprocess.run if runner is None else runner)(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0 or not done.stdout or len(done.stdout) > MAX_OUTPUT:
        return None
    try: data = json.loads(done.stdout.decode('utf-8'), object_pairs_hook=_no_dups)
    except (UnicodeDecodeError, ValueError): return None
    return validate_proof(data, installed, target, wanted)

def _git(repo: pathlib.Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    return subprocess.run(['/usr/bin/git', '--no-replace-objects', *args], cwd=repo, env=env,
                          check=True, capture_output=True, text=True, timeout=15).stdout

def _waiver_or_words(cwd: pathlib.Path, state, review_n: int, path: str, target: str, trees: dict) -> str | None:
    from pod import proof
    review = next((r for r in state.of('review') if r.get('n') == review_n), None)
    asg = state.assignments.get((review or {}).get('reviewer') or '') or {}
    words = asg.get('explicit_route') is True and (asg.get('review_exception') or {}).get('kind') == 'words'
    waived_ids = {f.get('finding') for f in state.of('waiver')}
    waiver = bool(waived_ids) and any(r.get('path') == path and r.get('id') in waived_ids
                                      for r in proof.findings(cwd, state, target, trees=trees))
    return 'waiver+words' if waiver and words else 'waiver' if waiver else 'words' if words else None

def _collect_proof(repo: pathlib.Path, installed: str, target: str, protected_files: list[str], *,
                   objectives_dir: pathlib.Path | None = None) -> dict | None:
    from pod import gitio, log, paths, proof
    from pod.errors import PodError
    try:
        for rev in (installed, target): _git(repo, 'cat-file', '-e', rev + '^{commit}')
        _git(repo, 'merge-base', '--is-ancestor', installed, target)
        range_commits = set(_git(repo, 'rev-list', f'{installed}..{target}').splitlines())
        target_blobs = gitio.blobs(repo, target, protected_files) if protected_files else {}
    except (OSError, subprocess.SubprocessError, PodError):
        return None
    obj_dir = (paths.objectives_home() / REPO_ID) if objectives_dir is None else pathlib.Path(objectives_dir)
    by_merge, problems = {}, [] if obj_dir.is_dir() else ['Pod objective log directory is missing']
    for entry in sorted(obj_dir.glob('*.jsonl')) if obj_dir.is_dir() else ():
        try: state = proof.fold(log.read(entry))
        except (OSError, PodError, ValueError, KeyError, TypeError) as exc:
            problems.append(f'Unreadable objective log {entry.name}: {exc}')
            continue
        for fact in state.of('effect'):
            if fact.get('effect') == 'merge' and fact.get('phase') == 'outcome' and fact.get('merged') is True and fact.get('merge_commit') in range_commits:
                by_merge[fact['merge_commit']] = state
    covered, uncovered, waived_or_words, trees = {}, {}, {}, {}
    for path in sorted(set(protected_files)):
        blob = target_blobs.get(path)
        if not _hex40(blob): return None
        last = _git(repo, 'log', '-n', '1', '--format=%H', f'{installed}..{target}', '--', path).strip()
        state = by_merge.get(last)
        if not last or state is None:
            uncovered[path] = blob
            problems.append(f'{path}: merge commit {(last or "unknown")[:12]} has no delivered Pod objective')
            continue
        cov = proof._covered(repo, state, target, {path: blob}, None, trees, frozenset({state.id}))
        if path in cov:
            covered[path] = blob
            if note := _waiver_or_words(repo, state, cov[path], path, target, trees):
                waived_or_words[path] = note
        else:
            uncovered[path] = blob
    return {'installed_commit': installed, 'target_commit': target,
            'covered': covered, 'uncovered': uncovered, 'waived_or_words': waived_or_words, 'problems': problems}

def _child_main(argv=None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    if len(args) != 4: return 2
    try: files = json.loads(args[3])
    except ValueError: return 2
    result = _collect_proof(pathlib.Path(args[0]), args[1], args[2], files)
    if result is None: return 1
    sys.stdout.write(json.dumps(result, sort_keys=True))
    return 0
