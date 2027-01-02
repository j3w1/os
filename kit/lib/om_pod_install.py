"""Offline verified placement and owned-only repair of Pod from an installed OS release (activation off)."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime, timezone
import fcntl, grp, hashlib, json, os, pwd, re, secrets, select, shlex, shutil, stat, subprocess, sys, tempfile, time
from pathlib import Path

import om_core as c
import om_install
import om_toolchain as tc

RECEIPT_SCHEMA, LEGACY_RECEIPT_SCHEMA, SNAPSHOT_SCHEMA = 'os-pod-install/v1', 'pod-install/v1', 'os-pod-snapshot/v1'
LAUNCHER_MARKER, OS_REPAIR = '# os-pod-launcher/v1', 'sudo omctl host update apply'
DEFER_STATE_PLACE, DEFER_STATE_RESTORE = 'Pod not placed yet', 'OS is back, Pod not yet'
DEFAULT_NEXT_TRY = 'retry via OS release lane (omctl host update apply / resume) after active Pod callers exit'
UPSTREAM_ATTRIBUTION = {
    'repo': 'https://github.com/j3w1/pod.git', 'commit': '27b88a53a33bd16c5dfcfee460bba7592db54d9e',
    'version': '0.23.115', 'bundle_digest': '97e4d4abe7db92ff68573ae07f98301ab5aa83f61a55bea4ac0a07aa8bb574c8',
}
REQUIRED_ENTRIES = frozenset({'SKILL.md', 'VERSION', '__init__.py', '__main__.py',
                              'installer.py', 'scripts/pod.py', 'agents/openai.yaml', 'models/registry.json'})
LOCK_BOUNDARIES = {'install_lock': '.install.lock', 'runtime_lock': '.runtime.lock', 'order': ('install_lock', 'runtime_lock'),
                   'writer_mode': 'exclusive_nonblocking_defer', 'caller_mode': 'shared_bounded_wait',
                   'critical_section_no_pod_import': True}
_VER_RE, _SHA1_RE, _SHA256_RE = re.compile(r'\d+\.\d+\.\d+\Z'), re.compile(r'[0-9a-f]{40}\Z'), re.compile(r'[0-9a-f]{64}\Z')
_ATTEMPT_ID_RE, _TX_ID_RE = re.compile(r'[0-9a-f]{32}\Z'), re.compile(r'[A-Za-z0-9._-]{1,64}\Z')
_POD_CANDIDATE_RE = re.compile(r'^(?:python(?:\d+(?:\.\d+)*)?|pod|sh|dash|bash)$')
_PATH_ENV_KEYS = ('XDG_DATA_HOME', 'XDG_CONFIG_HOME', 'XDG_STATE_HOME', 'CLAUDE_CONFIG_DIR', 'CODEX_HOME', 'POD_CONFIG_HOME', 'POD_STATE_HOME')
_DFLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FFLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


PREWRITE_REFUSAL_CODES = frozenset({
    'invalid_input', 'redirected_path', 'invalid_bundle', 'invalid_receipt',
    'foreign_path', 'unowned_files', 'unverified_repair', 'invalid_snapshot',
    'later_edit', 'unsafe_file',
})


class PodInstallError(ValueError):
    """Refused placement or repair input/state; nothing was promoted."""


class PodInstallPrewriteRefusal(PodInstallError):
    """Refusal proved before any live Pod path was written."""
    def __init__(self, message: str, *, code: str) -> None:
        if code not in PREWRITE_REFUSAL_CODES:
            raise ValueError(f'Unknown pre-write refusal code: {code!r}')
        super().__init__(message)
        self.code = code


class PodInstallDeferred(PodInstallError):
    """Conflicting active caller or uncertain handoff; nothing was changed."""
    def __init__(self, reason: str, *, state: str = DEFER_STATE_PLACE,
                 blocker: Mapping[str, object] | None = None, next_try: str = DEFAULT_NEXT_TRY) -> None:
        super().__init__(reason)
        self.state, self.reason, self.next_try = state, reason, next_try
        self.blocker = dict(blocker) if blocker else {'kind': 'uncertain', 'pid': None, 'name': None, 'detail': reason}

    def to_dict(self) -> dict:
        return {'action': 'deferred', 'state': self.state, 'reason': self.reason,
                'blocker': dict(self.blocker), 'next_try': self.next_try, 'written': False}


def resolve_paths(home: Path | None = None, *, env: Mapping[str, str] | None = None) -> dict[str, Path]:
    mapping = os.environ if env is None else env
    base = c.HOME if home is None else Path(home)
    if not base.is_absolute():
        raise PodInstallPrewriteRefusal('Owner home must be an absolute path', code='invalid_input')
    os_env = c.env_values() if base == c.HOME else {}

    def env_dir(name: str, fallback: Path) -> Path:
        raw = mapping.get(name)
        if raw is None:
            return Path(os_env[name]) if name in ('CLAUDE_CONFIG_DIR', 'XDG_DATA_HOME') and name in os_env else fallback
        p = Path(raw)
        if not raw or len(raw) > 4096 or '\x00' in raw or not p.is_absolute() or (p.exists() and not p.is_dir()):
            raise PodInstallPrewriteRefusal(f'{name} must be an absolute directory path', code='invalid_input')
        if name in ('CLAUDE_CONFIG_DIR', 'XDG_DATA_HOME') and name in os_env and p != Path(os_env[name]):
            raise PodInstallPrewriteRefusal(f'{name} disagrees with OS value {os_env[name]}', code='invalid_input')
        return p

    data = env_dir('XDG_DATA_HOME', base / '.local/share') / 'pod'
    claude = env_dir('CLAUDE_CONFIG_DIR', base / '.claude')
    return {
        'home': base, 'data': data, 'claude': claude, 'codex': env_dir('CODEX_HOME', base / '.agents'),
        'config': env_dir('POD_CONFIG_HOME', env_dir('XDG_CONFIG_HOME', base / '.config') / 'pod'),
        'state': env_dir('POD_STATE_HOME', env_dir('XDG_STATE_HOME', base / '.local/state') / 'pod'),
        'canonical': base / '.agents/skills/pod', 'claude_link': claude / 'skills/pod',
        'launcher': Path(c.pod_bin(base)), 'receipt': data / 'install.json',
        'install_lock': data / '.install.lock', 'runtime_lock': data / '.runtime.lock',
    }


def _refuse_redirected(paths: dict[str, Path]) -> None:
    home = paths['home']
    if home.is_symlink() or not home.is_dir():
        raise PodInstallPrewriteRefusal(f'Refuse redirected or missing home: {home}', code='redirected_path')
    for target in (
        paths['data'], paths['data'] / 'preserved', paths['config'], paths['config'] / 'config.yaml',
        paths['state'], paths['state'] / 'objectives', paths['state'] / 'run-locks', paths['claude'],
        paths['claude_link'].parent, paths['codex'], paths['canonical'].parent, paths['launcher'].parent,
        paths['receipt'], paths['install_lock'], paths['runtime_lock'],
    ):
        stop = home if str(target).startswith(str(home) + os.sep) else Path('/')
        cur = target
        while True:
            if cur.is_symlink():
                raise PodInstallPrewriteRefusal(f'Refuse redirected path: {cur}', code='redirected_path')
            if cur == stop or cur.parent == cur:
                break
            cur = cur.parent


def bundle_digest_from_map(files: Mapping[str, bytes]) -> str:
    digest = hashlib.sha256()
    for name in sorted(files):
        data = files[name]
        digest.update(name.encode() + b'\0' + len(data).to_bytes(8, 'big') + data)
    return digest.hexdigest()


def _read_regular_nofollow(path: Path, *, limit: int = 64 * 1024) -> bytes:
    parent = os.open('/', _DFLAGS)
    try:
        for part in path.parent.parts[1:]:
            nxt = os.open(part, _DFLAGS, dir_fd=parent)
            os.close(parent)
            parent = nxt
        data, err = c.read_regular_file(parent, path.name, limit)
    finally:
        os.close(parent)
    if err is not None or data is None:
        raise PodInstallPrewriteRefusal(f'Unsafe or oversized file ({err}): {path}', code='unsafe_file')
    return data


def _walk_pod_tree(
    root: Path, *, strict_modes: bool = True, allowed_names: set[str] | None = None, require_entries: bool = True,
) -> dict[str, tuple[bytes, int]]:
    try:
        st = os.lstat(root)
    except OSError as exc:
        raise PodInstallPrewriteRefusal(f'Pod directory unavailable: {root}', code='invalid_bundle') from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise PodInstallPrewriteRefusal(f'Refuse redirected or non-directory Pod root: {root}', code='redirected_path')
    allowed_dirs = ({p.as_posix() for n in allowed_names for p in Path(n).parents if p.as_posix() != '.'}
                    if allowed_names is not None else None)
    out, pending, entries, total = {}, [('', os.open(root, _DFLAGS))], 0, 0
    try:
        while pending:
            prefix, fd = pending.pop()
            try:
                with os.scandir(fd) as listing:
                    for entry in listing:
                        entries += 1
                        rel, est = prefix + entry.name, os.lstat(entry.name, dir_fd=fd)
                        if entries > 4096 or stat.S_ISLNK(est.st_mode):
                            raise PodInstallPrewriteRefusal(f'Refuse symlink or oversized Pod directory at {rel}', code='invalid_bundle')
                        if stat.S_ISDIR(est.st_mode):
                            if entry.name == '__pycache__':
                                continue
                            if rel.count('/') >= 8 or (allowed_dirs is not None and rel not in allowed_dirs):
                                raise PodInstallPrewriteRefusal(f'Refuse foreign or deep directory in Pod tree: {rel}', code='invalid_bundle')
                            pending.append((rel + '/', os.open(entry.name, _DFLAGS, dir_fd=fd)))
                            continue
                        if not stat.S_ISREG(est.st_mode) or not tc.pod_bundle_name(rel) or (allowed_names is not None and rel not in allowed_names):
                            raise PodInstallPrewriteRefusal(f'Refuse foreign or non-regular entry in Pod tree: {rel}', code='invalid_bundle')
                        mode = stat.S_IMODE(est.st_mode)
                        if strict_modes and (est.st_mode & 0o7000 or mode & 0o022
                                             or (rel != 'scripts/pod.py' and (mode & 0o111))):
                            raise PodInstallPrewriteRefusal(f'Unsafe or unexpected mode on {rel}: {oct(mode)}', code='unsafe_file')
                        data, err = c.read_regular_file(fd, entry.name, 2 * 1024 * 1024)
                        if err is not None or data is None or (total := total + len(data)) > 32 * 1024 * 1024:
                            raise PodInstallPrewriteRefusal(f'Unsafe or oversized Pod file ({err or "total"}): {rel}', code='unsafe_file')
                        out[rel] = (data, 0o755 if rel == 'scripts/pod.py' else 0o644)
            finally:
                os.close(fd)
    finally:
        for _, fd in pending:
            os.close(fd)
    if require_entries and not REQUIRED_ENTRIES <= set(out):
        raise PodInstallPrewriteRefusal('Incomplete Pod bundle (missing ' + ', '.join(sorted(REQUIRED_ENTRIES - set(out))) + ')', code='invalid_bundle')
    return out


def _valid_os_release(value: object) -> bool:
    return (isinstance(value, dict) and bool(_VER_RE.fullmatch(str(value.get('version', ''))))
            and all(_SHA1_RE.fullmatch(str(value.get(k, ''))) for k in ('commit', 'tree'))
            and bool(_SHA256_RE.fullmatch(str(value.get('manifest_digest', '')))))


def _parse_receipt_bytes(raw: bytes) -> dict:
    try:
        value = json.loads(raw.decode('utf-8'))
    except (UnicodeError, ValueError) as exc:
        raise PodInstallPrewriteRefusal(f'Installation receipt is unreadable: {exc}', code='invalid_receipt') from exc
    if not isinstance(value, dict):
        raise PodInstallPrewriteRefusal('Installation receipt has an unsupported schema', code='invalid_receipt')
    target, prev, schema = value.get('target'), value.get('previous'), value.get('schema')
    ok = (schema == LEGACY_RECEIPT_SCHEMA
          or (schema == RECEIPT_SCHEMA and value.get('managed_by') == 'os' and _valid_os_release(value.get('os_release'))))
    if (not ok or value.get('status') not in ('installing', 'installed') or not isinstance(target, dict)
            or not _VER_RE.fullmatch(str(target.get('version', ''))) or not _SHA256_RE.fullmatch(str(target.get('digest', '')))
            or (prev is not None and (not isinstance(prev, dict) or not _SHA256_RE.fullmatch(str(prev.get('digest', '')))))):
        raise PodInstallPrewriteRefusal('Installation receipt has an unsupported schema', code='invalid_receipt')
    return value


def read_receipt(path: Path) -> dict | None:
    if path.is_symlink():
        raise PodInstallPrewriteRefusal(f'Installation receipt is redirected: {path}', code='invalid_receipt')
    if not path.exists():
        return None
    try:
        return _parse_receipt_bytes(_read_regular_nofollow(path))
    except OSError as exc:
        raise PodInstallPrewriteRefusal(f'Installation receipt is unreadable: {exc}', code='invalid_receipt') from exc


def is_os_managed(home: Path | None = None, *, env: Mapping[str, str] | None = None) -> bool:
    """Whether the receipt marks OS ownership (independent of skill discovery)."""
    try:
        rf = resolve_paths(home, env=env)['receipt']
        value = json.loads(_read_regular_nofollow(rf).decode('utf-8')) if not rf.is_symlink() and rf.exists() else None
    except (OSError, UnicodeError, ValueError, PodInstallError):
        return False
    return isinstance(value, dict) and (value.get('schema') == RECEIPT_SCHEMA or value.get('managed_by') == 'os')


def verify_release_source(release_root: Path, *, expected_owner_uid: int | None = None) -> dict:
    """Verify an installed OS release tree (`release.json` + `source-manifest.json`) and bind its Pod package."""
    root = Path(release_root)
    if root.is_symlink() or not root.is_dir():
        raise PodInstallPrewriteRefusal(f'Release root must be a real directory: {root}', code='invalid_input')
    try:
        for name in (c.RELEASE_FILE, c.MANIFEST_FILE, 'VERSION'):
            st = os.lstat(root / name)
            if (stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_mode & 0o022
                    or (expected_owner_uid is not None and st.st_uid != expected_owner_uid)):
                raise ValueError(f'unsafe release file: {name}')
        om_install.verify_kit_manifest(root)
        meta = json.loads((root / c.RELEASE_FILE).read_text(encoding='utf-8'))
        ver = (root / 'VERSION').read_text(encoding='ascii').strip()
    except (OSError, UnicodeError, ValueError) as exc:
        raise PodInstallPrewriteRefusal(f'Unverified installed release input: {exc}', code='invalid_input') from exc
    if not isinstance(meta, dict) or meta.get('schema_version') != 1 or meta.get('version') != ver:
        raise PodInstallPrewriteRefusal('Unverified installed release identity', code='invalid_input')
    os_rel = {'version': ver, 'commit': str(meta.get('source_commit') or ''),
              'tree': str(meta.get('source_tree') or ''), 'manifest_digest': str(meta.get('manifest_digest') or '')}
    if not _valid_os_release(os_rel):
        raise PodInstallPrewriteRefusal('Release identity is incomplete (requires version, commit, tree and manifest digest)', code='invalid_input')
    files = _walk_pod_tree(root / 'lib/pod', strict_modes=True)
    raw = {rel: data for rel, (data, _) in files.items()}
    version = UPSTREAM_ATTRIBUTION['version'] if bundle_digest_from_map(raw) == UPSTREAM_ATTRIBUTION['bundle_digest'] else os_rel['version']
    files['VERSION'] = ((version + '\n').encode('ascii'), 0o644)
    raw['VERSION'] = files['VERSION'][0]
    return {'os_release': os_rel, 'version': version, 'bundle_digest': bundle_digest_from_map(raw),
            'files': files, 'upstream': dict(UPSTREAM_ATTRIBUTION)}


def launcher_template(python: Path, canonical: Path) -> bytes:
    """Managed `~/.local/bin/pod`: runs `scripts/pod.py`, which takes `.runtime.lock` before first import."""
    script, py = shlex.quote(str(canonical / 'scripts/pod.py')), shlex.quote(str(python))
    return (
        f'#!/bin/sh\n{LAUNCHER_MARKER}\n'
        f'if [ ! -x {py} ] || [ ! -f {script} ]; then\n'
        f"  echo 'pod: installation incomplete; repair via OS: {OS_REPAIR}' >&2\n  exit 2\nfi\n"
        f'exec {py} -I {script} "$@"\n'
    ).encode()


def _atomic_bytes(path: Path, data: bytes, *, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.is_symlink() or path.is_symlink():
        raise PodInstallError(f'Refuse redirected owned path: {path}')
    fd, tmp = tempfile.mkstemp(prefix='.om-pod-', dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        om_install.fsync_directory(path.parent)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _atomic_symlink(link: Path, target: str) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    if link.parent.is_symlink():
        raise PodInstallError(f'Refuse redirected link parent: {link.parent}')
    tmp = link.parent / f'.om-pod-link-{os.getpid()}-{time.time_ns()}'
    try:
        os.symlink(target, tmp, target_is_directory=True)
        os.replace(tmp, link)
        om_install.fsync_directory(link.parent)
    finally:
        tmp.unlink(missing_ok=True)


def _launcher_state(launcher: Path, allowed: set[str]) -> str:
    if launcher.is_symlink():
        return 'symlink'
    if not launcher.exists():
        return 'missing'
    if not launcher.is_file() or launcher.stat().st_size > 16 * 1024:
        return 'foreign'
    return 'owned' if hashlib.sha256(launcher.read_bytes()).hexdigest() in allowed else 'foreign'


def _optional_digest(canonical: Path) -> str | None:
    try:
        return bundle_digest_from_map({k: v[0] for k, v in _walk_pod_tree(canonical, strict_modes=False).items()})
    except (OSError, PodInstallError):
        return None


def _classify_existing(paths: dict[str, Path], verified: dict, launcher_digest: str) -> tuple[str, dict | None]:
    receipt, canonical, claude_link, launcher = read_receipt(paths['receipt']), paths['canonical'], paths['claude_link'], paths['launcher']
    if canonical.is_symlink() or (canonical.exists() and not canonical.is_dir()):
        raise PodInstallPrewriteRefusal(f'Refuse foreign canonical skill path: {canonical}', code='foreign_path')
    if (claude_link.exists() or claude_link.is_symlink()) and (
        not claude_link.is_symlink() or claude_link.resolve(strict=False) != canonical.resolve(strict=False)
    ):
        raise PodInstallPrewriteRefusal(f'Refuse foreign Claude skill path: {claude_link}', code='foreign_path')
    known = {launcher_digest} | ({receipt['launcher_digest']} if receipt and isinstance(receipt.get('launcher_digest'), str) else set())
    lstate = _launcher_state(launcher, known)
    if lstate not in ('missing', 'owned'):
        raise PodInstallPrewriteRefusal(f'Refuse foreign or redirected Pod launcher: {launcher}', code='foreign_path')
    if receipt is None:
        if canonical.exists() or claude_link.is_symlink() or lstate != 'missing':
            raise PodInstallPrewriteRefusal('Refuse unowned or foreign Pod files without a verified receipt', code='unowned_files')
        return 'installed', None
    if receipt['schema'] == LEGACY_RECEIPT_SCHEMA:
        actual = _optional_digest(canonical) if canonical.is_dir() else None
        if receipt['status'] != 'installed' or actual != receipt['target']['digest'] or lstate != 'owned' or not claude_link.is_symlink():
            raise PodInstallPrewriteRefusal('Refuse repair of unverified standalone Pod placement; only verified owned placements may be repaired', code='unverified_repair')
        return 'upgraded', receipt
    actual, rt_ok = (_optional_digest(canonical) if canonical.is_dir() else None), (not paths['runtime_lock'].is_symlink() and paths['runtime_lock'].is_file())
    if (receipt['status'] == 'installed' and actual == verified['bundle_digest'] and receipt.get('os_release') == verified['os_release']
            and _launcher_state(launcher, {launcher_digest}) == 'owned' and claude_link.is_symlink() and rt_ok):
        return 'current', receipt
    if receipt['status'] == 'installed' and actual == receipt['target']['digest'] and lstate == 'owned' and claude_link.is_symlink() and rt_ok:
        return 'upgraded', receipt
    if canonical.is_dir():
        _walk_pod_tree(canonical, strict_modes=False, allowed_names=set(verified['files']), require_entries=False)
    return 'repaired', receipt


def _lock_exclusive(path: Path, label: str, *, create: bool = False) -> int | None:
    if path.is_symlink():
        raise PodInstallPrewriteRefusal(f'Refuse redirected lock file: {path}', code='redirected_path')
    flags = (os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC) if create else _FFLAGS
    try:
        fd = os.open(path, flags, 0o600)
    except FileNotFoundError:
        if not create:
            return None
        raise
    except OSError as exc:
        raise PodInstallDeferred(f'Uncertain handoff: cannot access {label}: {exc}',
                                 blocker={'kind': 'uncertain', 'pid': None, 'name': label, 'detail': str(exc)}) from exc
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise PodInstallDeferred(f'Busy: active process holds {label}',
                                 blocker={'kind': 'lock', 'pid': None, 'name': label, 'detail': f'active process holds {label}'}) from None
    if create:
        return fd
    fcntl.flock(fd, fcntl.LOCK_UN)
    os.close(fd)
    return None


def _proc_exited(pid_dir: Path) -> bool:
    try:
        raw = (pid_dir / 'stat').read_text(encoding='utf-8', errors='replace')
    except (FileNotFoundError, ProcessLookupError):
        return not pid_dir.exists()
    except OSError:
        return False
    return (end := raw.rfind(')')) != -1 and raw[end + 2:end + 3] in ('Z', 'X', 'x')


def _descendant_pids(root_pid: int, proc_root: Path = Path('/proc')) -> set[int]:
    """Return `root_pid` and its live descendants from `proc_root` so host scans skip our own `as_owner` child."""
    children: dict[int, list[int]] = {}
    try: entries = list(proc_root.iterdir())
    except OSError: return {root_pid}
    for pid_dir in entries:
        if not pid_dir.name.isdigit(): continue
        try:
            raw = (pid_dir / 'stat').read_text(encoding='utf-8', errors='replace')
            parts = raw[raw.rfind(')') + 2:].split() if ')' in raw else []
            if len(parts) >= 2 and parts[1].lstrip('-').isdigit():
                children.setdefault(int(parts[1]), []).append(int(pid_dir.name))
        except OSError: continue
    seen, stack = {root_pid}, [root_pid]
    while stack:
        for ch in children.get(stack.pop(), ()):
            if ch not in seen: seen.add(ch); stack.append(ch)
    return seen


def _check_state_locks(paths: dict[str, Path]) -> None:
    for sub, pat in (('objectives', '*/*.jsonl'), ('run-locks', '*.lock')):
        folder = paths['state'] / sub
        if folder.is_symlink(): raise PodInstallPrewriteRefusal(f'Refuse redirected Pod state directory: {folder}', code='redirected_path')
        for path in sorted(folder.glob(pat)) if folder.is_dir() else ():
            if path.parent != folder and path.parent.is_symlink(): raise PodInstallPrewriteRefusal(f'Refuse redirected Pod state directory: {path.parent}', code='redirected_path')
            _lock_exclusive(path, path.name)


def _defer_proc(msg: str, kind: str, pid: int, name: str | None) -> None:
    raise PodInstallDeferred(msg, blocker={'kind': kind, 'pid': pid, 'name': name, 'detail': msg})


def _check_host_proc(
    paths: dict[str, Path], *, owner_uid: int, proc_root: Path = Path('/proc'),
    exclude_pids: set[int] | None = None, resolve_canonical: bool = True,
) -> None:
    if not proc_root.is_dir():
        raise PodInstallDeferred(f'Uncertain handoff: process table unavailable at {proc_root}')
    targets = {str(paths['canonical']), str(paths['claude_link']), str(paths['launcher']), str(paths['runtime_lock'])}
    if resolve_canonical and paths['canonical'].exists(): targets.add(str(paths['canonical'].resolve(strict=False)))
    excluded = {str(os.getpid())} | {str(p) for p in (exclude_pids or ())}
    matches = lambda text: any(text == t or text.startswith(t + '/') or t in text for t in targets)
    try:
        entries = list(proc_root.iterdir())
    except OSError as exc:
        raise PodInstallDeferred(f'Uncertain handoff: cannot list {proc_root}: {exc}') from exc
    for pid_dir in entries:
        if not pid_dir.name.isdigit() or pid_dir.name in excluded: continue
        pid_num = int(pid_dir.name)
        try:
            if pid_dir.stat().st_uid != owner_uid or _proc_exited(pid_dir): continue
            argv = [p.decode('utf-8', 'replace') for p in (pid_dir / 'cmdline').read_bytes().split(b'\x00') if p]
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError as exc:
            if _proc_exited(pid_dir): continue
            _defer_proc(f'Uncertain handoff: owner process {pid_dir.name} unreadable: {exc}', 'uncertain', pid_num, None)
        try: comm = (pid_dir / 'comm').read_text(encoding='utf-8', errors='replace').strip()
        except OSError: comm = ''
        pname = comm or (Path(argv[0]).name if argv else None)
        if any(matches(arg) for arg in argv):
            _defer_proc(f'Busy: active Pod process {pid_dir.name} matches target path', 'process', pid_num, pname)
        candidate = not argv or bool(_POD_CANDIDATE_RE.fullmatch(comm) or _POD_CANDIDATE_RE.fullmatch(Path(argv[0]).name))
        for probe in ('cwd', 'fd', 'maps'):
            item = pid_dir / probe
            try:
                if probe == 'cwd' and matches(os.readlink(item)):
                    _defer_proc(f'Busy: process {pid_dir.name} cwd is inside Pod', 'process', pid_num, pname)
                if probe == 'fd':
                    for fde in item.iterdir():
                        try:
                            if matches(os.readlink(fde)):
                                _defer_proc(f'Busy: process {pid_dir.name} holds open Pod file', 'process', pid_num, pname)
                        except (FileNotFoundError, ProcessLookupError):
                            continue
                elif probe == 'maps' and matches(item.read_text(encoding='utf-8', errors='replace')):
                    _defer_proc(f'Busy: process {pid_dir.name} maps Pod path', 'process', pid_num, pname)
            except (FileNotFoundError, ProcessLookupError):
                continue
            except OSError as exc:
                if candidate:
                    time.sleep(0.01)
                    if _proc_exited(pid_dir): break
                    _defer_proc(f'Uncertain handoff: owner Pod-candidate {pid_dir.name} ({probe}) unreadable: {exc}', 'uncertain', pid_num, pname)


def _check_active_callers(
    paths: dict[str, Path], *, owner_uid: int, proc_root: Path = Path('/proc'), exclude_pids: set[int] | None = None,
) -> None:
    _check_state_locks(paths)
    _check_host_proc(paths, owner_uid=owner_uid, proc_root=proc_root, exclude_pids=exclude_pids)


def _run_isolated(python: Path, parent_dir: Path, program: str, *args: str, env: Mapping[str, str]) -> subprocess.CompletedProcess:
    cmd = [str(python), '-I', '-B', '-c', 'import sys\nsys.path.insert(0, sys.argv[1])\n' + program, str(parent_dir), *args]
    return subprocess.run(cmd, cwd='/', env=dict(env), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)


def _result(action: str, verified: dict, paths: dict[str, Path], launcher_digest: str, receipt: dict, prefs: str) -> dict:
    return {'action': action, 'version': verified['version'], 'bundle_digest': verified['bundle_digest'],
            'os_release': verified['os_release'], 'upstream': verified['upstream'], 'previous': receipt.get('previous'),
            'launcher_digest': launcher_digest, 'files': sorted(verified['files']), 'receipt': receipt,
            'paths': {k: str(v) for k, v in paths.items()}, 'lock_boundaries': dict(LOCK_BOUNDARIES), 'preferences': prefs}


def _sha256(data: bytes) -> str: return hashlib.sha256(data).hexdigest()
def _json_bytes(obj: object) -> bytes: return (json.dumps(obj, sort_keys=True, indent=2) + '\n').encode('utf-8')


def receipt_order_key(receipt: Mapping | None) -> tuple[int, str]:
    """Compare Pod receipts by schema (`pod-install/v1` vs `os-pod-install/v1`), never by version number."""
    if receipt is None: return (0, '')
    schema = receipt.get('schema') if isinstance(receipt, Mapping) else None
    if schema == LEGACY_RECEIPT_SCHEMA: return (1, 'legacy')
    if schema == RECEIPT_SCHEMA and receipt.get('managed_by') == 'os': return (2, 'os')
    raise PodInstallError(f'Unsupported receipt schema for comparison: {schema!r}')


def _verify_solo_owner_group(owner_uid: int, gid: int) -> None:
    """Refuse group-readable snapshots unless `gid` belongs exclusively to `owner_uid`."""
    try:
        pw, gr = pwd.getpwuid(owner_uid), grp.getgrgid(gid)
        others = [u.pw_name for u in pwd.getpwall() if u.pw_gid == gid and u.pw_uid != owner_uid]
    except (KeyError, OSError) as exc:
        raise PodInstallPrewriteRefusal(f'Cannot verify owner group {gid} membership: {exc}', code='invalid_snapshot') from exc
    if (pw.pw_gid != gid and pw.pw_name not in gr.gr_mem) or any(m != pw.pw_name for m in gr.gr_mem) or others:
        raise PodInstallPrewriteRefusal(f'Refuse group-readable snapshot: group {gr.gr_name} ({gid}) is not solo owner group', code='invalid_snapshot')


def _artifacts_match(paths: dict[str, Path], bundle_digest: str, link_target: str, launcher_digest: str) -> bool:
    try:
        return (_optional_digest(paths['canonical']) == bundle_digest
                and paths['claude_link'].is_symlink() and os.readlink(paths['claude_link']) == link_target
                and paths['claude_link'].resolve(strict=False) == paths['canonical'].resolve(strict=False)
                and not paths['launcher'].is_symlink() and paths['launcher'].is_file()
                and os.access(paths['launcher'], os.X_OK)
                and _sha256(_read_regular_nofollow(paths['launcher'], limit=64 * 1024)) == launcher_digest)
    except (OSError, PodInstallError):
        return False


def new_attempt_id() -> str: return secrets.token_hex(16)
def _defer_with_phase(exc: PodInstallDeferred, phase: str, next_try: str) -> PodInstallDeferred:
    return PodInstallDeferred(exc.reason, state=(DEFER_STATE_RESTORE if phase == 'restore' else DEFER_STATE_PLACE),
                              blocker=exc.blocker, next_try=next_try)
def _superseded(attempt: Mapping[str, object] | None, reason: str, *, phase: str) -> dict:
    m = attempt if isinstance(attempt, Mapping) else {}
    return {'action': 'superseded', 'reason': reason, 'phase': phase, 'written': False,
            'transaction_id': m.get('transaction_id'), 'attempt_id': m.get('attempt_id')}


def _validate_attempt(attempt: Mapping[str, object], expected_phase: str) -> dict:
    if not isinstance(attempt, Mapping): raise PodInstallPrewriteRefusal('Pod attempt identity must be a mapping', code='invalid_input')
    tx, aid, phase = attempt.get('transaction_id'), attempt.get('attempt_id'), attempt.get('phase')
    if not isinstance(tx, str) or not _TX_ID_RE.fullmatch(tx): raise PodInstallPrewriteRefusal(f'Invalid Pod attempt transaction_id: {tx!r}', code='invalid_input')
    if not isinstance(aid, str) or not _ATTEMPT_ID_RE.fullmatch(aid): raise PodInstallPrewriteRefusal(f'Invalid Pod attempt attempt_id: {aid!r}', code='invalid_input')
    if phase != expected_phase: raise PodInstallPrewriteRefusal(f'Pod attempt phase {phase!r} does not match operation {expected_phase!r}', code='invalid_input')
    out: dict[str, object] = {'transaction_id': tx, 'attempt_id': aid, 'phase': phase}
    if attempt.get('expected_os_release') is not None:
        if not _valid_os_release(attempt['expected_os_release']): raise PodInstallPrewriteRefusal('Invalid expected_os_release in Pod attempt identity', code='invalid_input')
        out['expected_os_release'] = dict(attempt['expected_os_release'])
    if attempt.get('current_release_root') is not None:
        if not Path(str(attempt['current_release_root'])).is_absolute(): raise PodInstallPrewriteRefusal('current_release_root must be absolute', code='invalid_input')
        out['current_release_root'] = str(attempt['current_release_root'])
    if 'expected_receipt_sha256' in attempt:
        sha = attempt['expected_receipt_sha256']
        if sha is not None and (not isinstance(sha, str) or not _SHA256_RE.fullmatch(sha)): raise PodInstallPrewriteRefusal(f'Invalid expected_receipt_sha256: {sha!r}', code='invalid_input')
        out['expected_receipt_sha256'] = sha
    if 'expected_receipt_schema' in attempt:
        sch = attempt['expected_receipt_schema']
        if sch is not None and sch not in (LEGACY_RECEIPT_SCHEMA, RECEIPT_SCHEMA): raise PodInstallPrewriteRefusal(f'Invalid expected_receipt_schema: {sch!r}', code='invalid_input')
        out['expected_receipt_schema'] = sch
    return out

def _read_installed_os_release(release_root: Path) -> dict | None:
    try:
        real_root = Path(os.path.realpath(release_root))
        doc = json.loads(_read_regular_nofollow(real_root / 'release.json', limit=64 * 1024).decode('utf-8')) if real_root.is_dir() else None
    except (OSError, UnicodeError, ValueError, PodInstallError): return None
    if not isinstance(doc, dict): return None
    rel = {'version': doc.get('version'), 'commit': doc.get('source_commit'), 'tree': doc.get('source_tree'), 'manifest_digest': doc.get('manifest_digest')}
    return rel if _valid_os_release(rel) else None

def _check_attempt_under_lock(
    paths: dict[str, Path], attempt: dict | None, guard_check: Callable[[Mapping[str, object]], str | None] | None, *, phase: str,
) -> dict | None:
    if guard_check is not None and (reason := guard_check(attempt or {})): return _superseded(attempt, str(reason), phase=phase)
    if attempt is None: return None
    if attempt.get('expected_os_release') is not None and attempt.get('current_release_root'):
        if _read_installed_os_release(Path(str(attempt['current_release_root']))) != attempt['expected_os_release']:
            return _superseded(attempt, f'installed OS release changed (expected {attempt["expected_os_release"]["version"]})', phase=phase)
    if 'expected_receipt_sha256' in attempt or 'expected_receipt_schema' in attempt:
        if paths['receipt'].is_symlink(): raise PodInstallPrewriteRefusal(f'Installation receipt is redirected: {paths["receipt"]}', code='invalid_receipt')
        try: rbytes = _read_regular_nofollow(paths['receipt']) if paths['receipt'].exists() else None
        except OSError as exc: raise PodInstallPrewriteRefusal(f'Installation receipt is unreadable: {exc}', code='invalid_receipt') from exc
        rec = _parse_receipt_bytes(rbytes) if rbytes is not None else None
        if 'expected_receipt_sha256' in attempt and (None if rbytes is None else _sha256(rbytes)) != attempt['expected_receipt_sha256']:
            return _superseded(attempt, 'Pod receipt digest changed before placement', phase=phase)
        if 'expected_receipt_schema' in attempt and (None if rec is None else rec.get('schema')) != attempt['expected_receipt_schema']:
            return _superseded(attempt, 'Pod receipt schema changed before placement', phase=phase)
    return None


def _commit_placement(
    paths: dict[str, Path], *, files: Mapping[str, tuple[bytes, int]] | None, bundle_digest: str | None,
    link_target: str | None, launcher_bytes: bytes | None, launcher_digest: str | None,
    owner_uid: int, proc_root: Path, stage_prefix: str,
    prepare_under_lock: Callable[[], tuple[dict | None, bytes, bytes, Callable[[], dict]]],
    validate_stage: Callable[[Path, Path], None] | None = None, post_launcher: Callable[[], None] | None = None,
    interrupt_hook: Callable[[str], None] | None = None, phase: str = 'place', attempt: dict | None = None,
    guard_check: Callable[[Mapping[str, object]], str | None] | None = None, next_try: str = DEFAULT_NEXT_TRY,
    host_gate: Callable[[], dict | None] | None = None, check_proc: bool = True,
) -> dict:
    """One locked exchange path for both `place()` and `restore_prior()`: stage, lock, guard, swap, verify, receipt last."""
    hook = interrupt_hook or (lambda _step: None)
    stage_root = stage_pod = install_fd = runtime_fd = None
    write_started = False
    try:
        for key in ('install_lock', 'runtime_lock'):
            if paths[key].exists(): _lock_exclusive(paths[key], paths[key].name)
        _check_state_locks(paths)
        if check_proc: _check_host_proc(paths, owner_uid=owner_uid, proc_root=proc_root)
        if files is not None:
            paths['canonical'].parent.mkdir(parents=True, exist_ok=True, mode=0o755)
            stage_root = Path(tempfile.mkdtemp(prefix=stage_prefix, dir=paths['canonical'].parent))
            stage_pod = stage_root / 'pod'
            stage_pod.mkdir(mode=0o755)
            for rel, (data, mode) in sorted(files.items()):
                dest = stage_pod / rel
                dest.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
                with os.fdopen(os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode), 'wb') as s:
                    s.write(data)
                os.chmod(dest, mode)
            om_install.fsync_tree(stage_pod)
            if _optional_digest(stage_pod) != bundle_digest:
                raise PodInstallPrewriteRefusal('Staged Pod bundle digest mismatch', code='invalid_bundle')
            if validate_stage is not None: validate_stage(stage_root, stage_pod)
        paths['data'].mkdir(parents=True, exist_ok=True, mode=0o700)
        install_fd = _lock_exclusive(paths['install_lock'], '.install.lock', create=True)
        runtime_fd = _lock_exclusive(paths['runtime_lock'], '.runtime.lock', create=True)
        _check_state_locks(paths)
        if check_proc: _check_host_proc(paths, owner_uid=owner_uid, proc_root=proc_root)
        if host_gate is not None:
            gated = host_gate()
            if gated is not None: return gated
        sup = _check_attempt_under_lock(paths, attempt, guard_check, phase=phase)
        if sup is not None: return sup
        short_result, interim_bytes, final_bytes, finish_result = prepare_under_lock()
        if short_result is not None: return short_result
        write_started = True
        if interim_bytes:
            hook('before_installing_receipt'); _atomic_bytes(paths['receipt'], interim_bytes, mode=0o600); hook('after_installing_receipt')
        if files is None:
            if paths['canonical'].is_dir():
                trash = paths['canonical'].parent / f'.pod-remove-{os.getpid()}-{time.time_ns()}'
                os.rename(paths['canonical'], trash); om_install.fsync_directory(paths['canonical'].parent); shutil.rmtree(trash, ignore_errors=True)
            hook('after_bundle_swap')
            for key, step in (('claude_link', 'after_link_write'), ('launcher', 'after_launcher_write')):
                if paths[key].exists() or paths[key].is_symlink():
                    paths[key].unlink(); om_install.fsync_directory(paths[key].parent)
                hook(step)
            if any(paths[k].exists() or paths[k].is_symlink() for k in ('canonical', 'claude_link', 'launcher')):
                raise PodInstallError('Pod removal verification failed before removing receipt')
        else:
            if paths['canonical'].exists():
                om_install.exchange_dirs(stage_pod, paths['canonical']); shutil.rmtree(stage_pod, ignore_errors=True)
            else:
                os.rename(stage_pod, paths['canonical'])
            om_install.fsync_directory(paths['canonical'].parent); hook('after_bundle_swap')
            _atomic_symlink(paths['claude_link'], link_target); hook('after_link_write')
            _atomic_bytes(paths['launcher'], launcher_bytes, mode=0o755); hook('after_launcher_write')
            if post_launcher is not None: post_launcher()
            if not _artifacts_match(paths, bundle_digest, link_target, launcher_digest):
                raise PodInstallError('Pod verification failed after swap before final receipt write')
        hook('before_final_receipt')
        if files is None:
            if paths['receipt'].exists() or paths['receipt'].is_symlink():
                paths['receipt'].unlink(); om_install.fsync_directory(paths['receipt'].parent)
        else:
            _atomic_bytes(paths['receipt'], final_bytes, mode=0o600)
        hook('after_final_receipt')
    except PodInstallDeferred as exc:
        raise _defer_with_phase(exc, phase, next_try) from None
    except PodInstallPrewriteRefusal as exc:
        if write_started:
            raise PodInstallError(str(exc)) from None
        raise
    finally:
        for fd in (runtime_fd, install_fd):
            if fd is not None: os.close(fd)
        if stage_root is not None: shutil.rmtree(stage_root, ignore_errors=True)
    return finish_result()


def place(
    release_root: Path, *, home: Path | None = None, env: Mapping[str, str] | None = None, python: Path | None = None,
    expected_release_owner_uid: int | None = None, owner_uid: int | None = None, proc_root: Path = Path('/proc'),
    interrupt_hook: Callable[[str], None] | None = None, attempt: Mapping[str, object] | None = None,
    guard_check: Callable[[Mapping[str, object]], str | None] | None = None, next_try: str = DEFAULT_NEXT_TRY,
    host_gate: Callable[[], dict | None] | None = None, check_proc: bool = True,
) -> dict:
    """Place, upgrade, repeat or repair Pod offline from a verified installed OS release."""
    if os.geteuid() == 0:
        raise PodInstallPrewriteRefusal('Pod placement must run as the owner, never as root', code='invalid_input')
    norm_attempt = _validate_attempt(attempt, 'place') if attempt is not None else None
    verified = verify_release_source(release_root, expected_owner_uid=expected_release_owner_uid)
    paths = resolve_paths(home, env=os.environ if env is None else env)
    _refuse_redirected(paths)
    py = Path(getattr(sys, '_base_executable', None) or sys.executable) if python is None else Path(python)
    if not py.is_absolute() or not os.access(py, os.X_OK):
        raise PodInstallPrewriteRefusal(f'Python executable unavailable: {py}', code='invalid_input')
    launcher_bytes = launcher_template(py, paths['canonical'])
    launcher_digest = _sha256(launcher_bytes)
    action = 'pending'
    if norm_attempt is None and guard_check is None and host_gate is None:
        action, prior = _classify_existing(paths, verified, launcher_digest)
        if action == 'current':
            return _result('current', verified, paths, launcher_digest, prior, 'kept')
    target_uid = paths['home'].stat().st_uid if owner_uid is None else owner_uid
    st: dict = {'default_prefs': b'', 'first': False, 'prefs_created': False, 'action': action, 'record': None}

    def _validate(stage_root: Path, stage_pod: Path) -> None:
        with tempfile.TemporaryDirectory(prefix='om-pod-val-') as val_data:
            val = _run_isolated(
                py, stage_root,
                'from pathlib import Path\nfrom pod import installer, skill_validation\n'
                'skill_validation.validate_skill(Path(sys.argv[2]))\n'
                'print(installer.default_preferences(Path(sys.argv[2])).decode("utf-8"), end="")\n',
                str(stage_pod), env={'PATH': '/usr/bin:/bin', 'HOME': str(paths['home']),
                                     'XDG_DATA_HOME': val_data, 'PYTHONDONTWRITEBYTECODE': '1'},
            )
        if val.returncode != 0:
            raise PodInstallPrewriteRefusal('Staged Pod validation failed: ' + (val.stderr or val.stdout).strip()[:300], code='invalid_bundle')
        st['default_prefs'] = val.stdout.encode('utf-8')

    def _prepare():
        st['action'], cur = _classify_existing(paths, verified, launcher_digest)
        if st['action'] == 'current':
            return _result('current', verified, paths, launcher_digest, cur, 'kept'), b'', b'', lambda: {}
        prev = ({'version': cur['target']['version'], 'digest': cur['target']['digest'], 'schema': cur['schema']}
                if cur and cur.get('status') == 'installed' else (cur.get('previous') if cur else None))
        st['first'] = cur is None or (cur.get('status') == 'installing' and not cur.get('restoring')
                                      and (cur.get('first') is True or cur.get('previous') is None))
        rec = {'schema': RECEIPT_SCHEMA, 'managed_by': 'os', 'status': 'installing', 'previous': prev,
               'target': {'version': verified['version'], 'digest': verified['bundle_digest']},
               'os_release': verified['os_release'], 'upstream': verified['upstream'], **({'first': True} if st['first'] else {}),
               'canonical': str(paths['canonical']), 'claude_link': str(paths['claude_link']),
               'launcher': str(paths['launcher']), 'launcher_digest': launcher_digest, 'updated_at': datetime.now(timezone.utc).isoformat()}
        final = {k: v for k, v in rec.items() if k != 'first'} | {'status': 'installed'}
        st['record'] = final
        return None, _json_bytes(rec), _json_bytes(final), _finish

    def _seed_prefs() -> None:
        cfg = paths['config'] / 'config.yaml'
        if st['first'] and not cfg.exists() and not cfg.is_symlink():
            _atomic_bytes(cfg, st['default_prefs'], mode=0o600); st['prefs_created'] = True

    def _finish() -> dict:
        prefs = 'absent'
        if (paths['config'] / 'config.yaml').exists():
            rb = _run_isolated(
                py, paths['canonical'].parent,
                'import json\nfrom pathlib import Path\nfrom pod import routefile\n'
                'print(json.dumps({"status": routefile.load_raw(Path(sys.argv[2])).status}))\n',
                str(paths['config'] / 'config.yaml'),
                env={'PATH': '/usr/bin:/bin', 'HOME': str(paths['home']), 'XDG_DATA_HOME': str(paths['data'].parent),
                     'POD_CONFIG_HOME': str(paths['config']), 'PYTHONDONTWRITEBYTECODE': '1'},
            )
            if rb.returncode != 0:
                raise PodInstallError('Placed bundle could not read preferences: ' + rb.stderr.strip()[:200])
            try:
                prefs = 'created' if st['prefs_created'] else ('kept' if json.loads(rb.stdout).get('status') == 'ok' else 'invalid')
            except ValueError as exc:
                raise PodInstallError('Placed bundle returned invalid preferences report') from exc
        return _result(st['action'], verified, paths, launcher_digest, st['record'], prefs)

    return _commit_placement(
        paths, files=verified['files'], bundle_digest=verified['bundle_digest'],
        link_target=os.path.relpath(paths['canonical'], paths['claude_link'].parent),
        launcher_bytes=launcher_bytes, launcher_digest=launcher_digest, owner_uid=target_uid, proc_root=proc_root,
        stage_prefix='.pod-stage-', prepare_under_lock=_prepare, validate_stage=_validate,
        post_launcher=_seed_prefs, interrupt_hook=interrupt_hook, phase='place',
        attempt=norm_attempt, guard_check=guard_check, next_try=next_try, host_gate=host_gate, check_proc=check_proc,
    )


def snapshot_prior(
    dest: Path, *, home: Path | None = None, env: Mapping[str, str] | None = None,
    owner_uid: int | None = None, owner_gid: int | None = None, machine_lock_version: str | None = None,
) -> dict:
    """Verify and retain prior Pod state offline (dormant until A1b); root uses 0750/0640 only for solo owner group."""
    dest = Path(dest)
    if not dest.is_absolute() or any(p.is_symlink() for p in (dest, *dest.parents)) or dest.exists():
        raise PodInstallError(f'Snapshot destination is invalid, redirected or already exists: {dest}')
    paths = resolve_paths(home, env=os.environ if env is None else env)
    _refuse_redirected(paths)
    home_st, as_root = paths['home'].stat(), (os.geteuid() == 0)
    uid, gid = (home_st.st_uid if owner_uid is None else owner_uid), (home_st.st_gid if owner_gid is None else owner_gid)
    if as_root:
        _verify_solo_owner_group(uid, gid)
    if paths['receipt'].is_symlink():
        raise PodInstallError(f'Installation receipt is redirected: {paths["receipt"]}')
    try:
        rbytes = _read_regular_nofollow(paths['receipt']) if paths['receipt'].exists() else None
    except OSError as exc:
        raise PodInstallError(f'Prior Pod receipt unreadable during snapshot: {exc}') from exc
    receipt = _parse_receipt_bytes(rbytes) if rbytes is not None else None
    dest.parent.mkdir(parents=True, exist_ok=True)
    stage = dest.parent / f'.pod-snap-{os.getpid()}-{time.time_ns()}'
    stage.mkdir(mode=0o700)
    try:
        if receipt is None:
            if any(paths[k].exists() or paths[k].is_symlink() for k in ('canonical', 'claude_link', 'launcher', 'receipt')):
                raise PodInstallError('Refuse snapshot of unowned Pod files without a verified receipt')
            meta = {'schema': SNAPSHOT_SCHEMA, 'present': False, 'receipt_schema': None, 'version': None, 'os_release': None,
                    'bundle_digest': None, 'launcher_sha256': None, 'claude_link_target': None, 'receipt_sha256': None,
                    'machine_lock_version': machine_lock_version, 'file_digests': {}, 'bytes_total': 0}
        else:
            if receipt.get('status') != 'installed':
                raise PodInstallError('Prior Pod receipt is not in installed state')
            raw = {rel: data for rel, (data, _) in _walk_pod_tree(paths['canonical'], strict_modes=False).items()}
            bdigest, clink = bundle_digest_from_map(raw), paths['claude_link']
            if bdigest != receipt['target']['digest']:
                raise PodInstallError('Prior Pod bundle digest disagrees with receipt')
            try:
                link_target = os.readlink(clink) if clink.is_symlink() else ''
            except OSError as exc:
                raise PodInstallError(f'Prior Pod Claude skill link unreadable during snapshot: {exc}') from exc
            if not link_target or (clink.parent / link_target).resolve(strict=False) != paths['canonical'].resolve(strict=False):
                raise PodInstallError('Prior Pod Claude skill link is missing or redirected')
            lbytes = _read_regular_nofollow(paths['launcher'], limit=64 * 1024)
            lsha, exp_lsha = _sha256(lbytes), receipt.get('launcher_digest')
            if (isinstance(exp_lsha, str) and lsha != exp_lsha) or (
                    not isinstance(exp_lsha, str) and b'pod-launcher' not in lbytes and LAUNCHER_MARKER.encode() not in lbytes):
                raise PodInstallError('Prior Pod launcher disagrees with receipt or is foreign')
            try:
                unchanged = (not paths['receipt'].is_symlink() and paths['receipt'].exists()
                             and _read_regular_nofollow(paths['receipt']) == rbytes
                             and clink.is_symlink() and os.readlink(clink) == link_target)
            except (OSError, PodInstallError):
                unchanged = False
            if not unchanged:
                raise PodInstallError('Prior Pod changed during snapshot')
            for rel, data in sorted(raw.items()):
                fp = stage / 'bundle' / rel; fp.parent.mkdir(parents=True, exist_ok=True); fp.write_bytes(data)
            (stage / 'launcher').write_bytes(lbytes); (stage / 'receipt.json').write_bytes(rbytes)
            meta = {'schema': SNAPSHOT_SCHEMA, 'present': True, 'receipt_schema': receipt['schema'], 'version': receipt['target']['version'],
                    'os_release': receipt.get('os_release'), 'bundle_digest': bdigest, 'launcher_sha256': lsha, 'claude_link_target': link_target,
                    'receipt_sha256': _sha256(rbytes), 'machine_lock_version': machine_lock_version,
                    'file_digests': {rel: _sha256(d) for rel, d in sorted(raw.items())},
                    'bytes_total': len(lbytes) + len(rbytes) + sum(len(d) for d in raw.values())}
        mbytes = _json_bytes(meta); (stage / 'snapshot.json').write_bytes(mbytes)
        dmode, fmode = (0o750, 0o640) if as_root else (0o700, 0o600)
        for cur, _dirs, fnames in os.walk(stage, topdown=False, followlinks=False):
            for p, mode in [*((Path(cur) / f, fmode) for f in fnames), (Path(cur), dmode)]:
                if as_root: os.chown(p, 0, gid)
                os.chmod(p, mode)
        om_install.fsync_tree(stage); os.rename(stage, dest); om_install.fsync_directory(dest.parent)
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True); raise
    return {**meta, 'snapshot_path': str(dest), 'snapshot_manifest_sha256': _sha256(mbytes)}


def verify_snapshot(
    snapshot_dir: Path, *, expected_manifest_sha256: str | None = None,
    expected_root_uid: int | None = None, expected_owner_uid: int | None = None,
) -> dict:
    """Verify a retained prior Pod snapshot offline (permissions, solo-owner group, digests, receipt and bundle)."""
    root, checked_gids = Path(snapshot_dir), set()
    if not root.is_absolute() or any(p.is_symlink() for p in (root, *root.parents)):
        raise PodInstallPrewriteRefusal(f'Unsafe prior Pod snapshot path: {root}', code='invalid_snapshot')

    def _safe(path: Path, *, is_dir: bool = False) -> None:
        try:
            st = os.lstat(path)
        except OSError as exc:
            raise PodInstallPrewriteRefusal(f'Prior Pod snapshot unavailable: {path}', code='invalid_snapshot') from exc
        if (stat.S_ISLNK(st.st_mode) or not (stat.S_ISDIR(st.st_mode) if is_dir else stat.S_ISREG(st.st_mode))
                or st.st_mode & 0o7027 or (expected_root_uid is not None and st.st_uid != expected_root_uid)):
            raise PodInstallPrewriteRefusal(f'Unsafe prior Pod snapshot entry: {path}', code='invalid_snapshot')
        if st.st_mode & 0o050 and st.st_gid not in checked_gids:
            if expected_owner_uid is None:
                raise PodInstallPrewriteRefusal(f'Group-readable snapshot requires expected_owner_uid: {path}', code='invalid_snapshot')
            _verify_solo_owner_group(expected_owner_uid, st.st_gid); checked_gids.add(st.st_gid)

    _safe(root, is_dir=True); _safe(root / 'snapshot.json')
    mbytes = _read_regular_nofollow(root / 'snapshot.json', limit=512 * 1024); msha = _sha256(mbytes)
    if expected_manifest_sha256 is not None and msha != expected_manifest_sha256:
        raise PodInstallPrewriteRefusal('Prior Pod snapshot manifest digest mismatch', code='invalid_snapshot')
    try:
        meta = json.loads(mbytes.decode('utf-8'))
    except (UnicodeError, ValueError) as exc:
        raise PodInstallPrewriteRefusal(f'Prior Pod snapshot manifest unreadable: {exc}', code='invalid_snapshot') from exc
    if not isinstance(meta, dict) or meta.get('schema') != SNAPSHOT_SCHEMA or type(meta.get('present')) is not bool:
        raise PodInstallPrewriteRefusal('Prior Pod snapshot manifest has unsupported schema', code='invalid_snapshot')
    try:
        top_entries = {p.name for p in root.iterdir()}
    except OSError as exc:
        raise PodInstallPrewriteRefusal(f'Prior Pod snapshot directory unreadable: {exc}', code='invalid_snapshot') from exc
    if top_entries != ({'bundle', 'launcher', 'receipt.json', 'snapshot.json'} if meta['present'] else {'snapshot.json'}):
        raise PodInstallPrewriteRefusal('Prior Pod snapshot contains unexpected or missing top-level entries', code='invalid_snapshot')
    if not meta['present']:
        return {'meta': meta, 'manifest_sha256': msha, 'files': {}, 'launcher_bytes': b'', 'receipt_bytes': b'', 'receipt': None}
    for name in ('launcher', 'receipt.json'): _safe(root / name)
    _safe(root / 'bundle', is_dir=True)
    try:
        for cur, dirs, fnames in os.walk(root / 'bundle', onerror=om_install._raise_walk_error, followlinks=False):
            _safe(Path(cur), is_dir=True)
            for p, d in [*((Path(cur) / n, True) for n in dirs), *((Path(cur) / n, False) for n in fnames)]: _safe(p, is_dir=d)
    except OSError as exc:
        raise PodInstallPrewriteRefusal(f'Prior Pod snapshot bundle unreadable: {exc}', code='invalid_snapshot') from exc
    files = _walk_pod_tree(root / 'bundle', strict_modes=False)
    raw = {rel: data for rel, (data, _) in files.items()}
    lbytes, rbytes, link_target = _read_regular_nofollow(root / 'launcher', limit=64 * 1024), _read_regular_nofollow(root / 'receipt.json'), meta.get('claude_link_target')
    if ({rel: _sha256(d) for rel, d in raw.items()} != meta.get('file_digests') or bundle_digest_from_map(raw) != meta.get('bundle_digest')
            or _sha256(lbytes) != meta.get('launcher_sha256') or _sha256(rbytes) != meta.get('receipt_sha256')
            or not isinstance(link_target, str) or not link_target or '\x00' in link_target):
        raise PodInstallPrewriteRefusal('Prior Pod snapshot digest or link metadata mismatch', code='invalid_snapshot')
    receipt = _parse_receipt_bytes(rbytes)
    if (receipt.get('status') != 'installed' or receipt.get('schema') != meta.get('receipt_schema')
            or receipt['target']['version'] != meta.get('version') or receipt['target']['digest'] != meta['bundle_digest']
            or receipt.get('os_release') != meta.get('os_release')
            or (receipt.get('launcher_digest') is not None and receipt['launcher_digest'] != meta.get('launcher_sha256'))):
        raise PodInstallPrewriteRefusal('Prior Pod snapshot receipt inconsistent', code='invalid_snapshot')
    return {'meta': meta, 'manifest_sha256': msha, 'files': files, 'launcher_bytes': lbytes, 'receipt_bytes': rbytes, 'receipt': receipt}


def _matches_snapshot(paths: dict[str, Path], snap: dict) -> bool:
    meta = snap['meta']
    if not meta['present']:
        return not any(paths[k].exists() or paths[k].is_symlink() for k in ('canonical', 'claude_link', 'launcher', 'receipt'))
    try:
        return (_artifacts_match(paths, meta['bundle_digest'], meta['claude_link_target'], meta['launcher_sha256'])
                and not paths['receipt'].is_symlink() and paths['receipt'].exists()
                and _sha256(_read_regular_nofollow(paths['receipt'])) == meta['receipt_sha256'])
    except (OSError, PodInstallError):
        return False


def live_matches_known_copy(
    snapshot_dir: Path, *, home: Path, env: Mapping[str, str] | None = None,
    expected_manifest_sha256: str | None = None, expected_snapshot_uid: int | None = None,
    owner_uid: int | None = None, candidate_bundle_digest: str | None = None,
    candidate_launcher_digest: str | None = None,
) -> str | None:
    """Read-only digest check: 'prior' if live Pod matches snapshot, 'candidate' if full candidate, else None."""
    try:
        paths = resolve_paths(home, env=env)
        _refuse_redirected(paths)
        target_uid = paths['home'].stat().st_uid if owner_uid is None else owner_uid
        snap = verify_snapshot(snapshot_dir, expected_manifest_sha256=expected_manifest_sha256,
                               expected_root_uid=expected_snapshot_uid, expected_owner_uid=target_uid)
        if _matches_snapshot(paths, snap):
            return 'prior'
        if (isinstance(candidate_bundle_digest, str) and _SHA256_RE.fullmatch(candidate_bundle_digest)
                and isinstance(candidate_launcher_digest, str) and _SHA256_RE.fullmatch(candidate_launcher_digest)
                and paths['claude_link'].is_symlink()):
            link_target = os.readlink(paths['claude_link'])
            receipt = read_receipt(paths['receipt'])
            if (_artifacts_match(paths, candidate_bundle_digest, link_target, candidate_launcher_digest)
                    and isinstance(receipt, dict) and receipt.get('schema') == RECEIPT_SCHEMA
                    and receipt.get('managed_by') == 'os' and receipt.get('status') == 'installed'
                    and (receipt.get('target') or {}).get('digest') == candidate_bundle_digest
                    and receipt.get('launcher_digest') == candidate_launcher_digest):
                return 'candidate'
    except (OSError, ValueError, PodInstallError):
        return None
    return None


def _check_no_later_edit(paths: dict[str, Path], snap: dict, allowed_d: set[str], allowed_l: set[str]) -> None:
    meta = snap['meta']
    known_d = ({meta['bundle_digest']} if meta['bundle_digest'] else set()) | allowed_d
    known_l = ({meta['launcher_sha256']} if meta['launcher_sha256'] else set()) | allowed_l
    if paths['canonical'].is_symlink() or (paths['canonical'].exists() and not paths['canonical'].is_dir()) or (
            paths['canonical'].is_dir() and _optional_digest(paths['canonical']) not in known_d):
        raise PodInstallPrewriteRefusal('Later edit detected in Pod bundle; holding for reconciliation', code='later_edit')
    if paths['launcher'].is_symlink() or (paths['launcher'].exists() and not paths['launcher'].is_file()) or (
            paths['launcher'].is_file() and _sha256(_read_regular_nofollow(paths['launcher'], limit=64 * 1024)) not in known_l):
        raise PodInstallPrewriteRefusal('Later edit detected in Pod launcher; holding for reconciliation', code='later_edit')
    clink = paths['claude_link']
    if (clink.exists() or clink.is_symlink()) and (not clink.is_symlink() or clink.resolve(strict=False) != paths['canonical'].resolve(strict=False)):
        raise PodInstallPrewriteRefusal('Later edit detected in Pod Claude skill link; holding for reconciliation', code='later_edit')
    receipt = read_receipt(paths['receipt'])
    if receipt is not None and (receipt['target']['digest'] not in known_d
                                or (receipt.get('launcher_digest') is not None and receipt['launcher_digest'] not in known_l)):
        raise PodInstallPrewriteRefusal('Later edit detected in Pod receipt; holding for reconciliation', code='later_edit')


def restore_prior(
    snapshot_dir: Path, *, home: Path | None = None, env: Mapping[str, str] | None = None,
    expected_manifest_sha256: str | None = None, expected_snapshot_uid: int | None = None,
    allowed_current_digests: set[str] | None = None, allowed_current_launchers: set[str] | None = None,
    owner_uid: int | None = None, proc_root: Path = Path('/proc'), interrupt_hook: Callable[[str], None] | None = None,
    attempt: Mapping[str, object] | None = None, guard_check: Callable[[Mapping[str, object]], str | None] | None = None,
    next_try: str = DEFAULT_NEXT_TRY, host_gate: Callable[[], dict | None] | None = None, check_proc: bool = True,
) -> dict:
    """Restore a verified prior Pod snapshot offline via `_commit_placement`, preserving preferences/state."""
    if os.geteuid() == 0:
        raise PodInstallPrewriteRefusal('Pod restore must run as the owner, never as root', code='invalid_input')
    norm_attempt = _validate_attempt(attempt, 'restore') if attempt is not None else None
    paths = resolve_paths(home, env=os.environ if env is None else env)
    _refuse_redirected(paths)
    target_uid = paths['home'].stat().st_uid if owner_uid is None else owner_uid
    snap = verify_snapshot(snapshot_dir, expected_manifest_sha256=expected_manifest_sha256,
                           expected_root_uid=expected_snapshot_uid, expected_owner_uid=target_uid)
    meta, allowed_d, allowed_l = snap['meta'], set(allowed_current_digests or ()), set(allowed_current_launchers or ())
    if meta['present'] and (paths['claude_link'].parent / meta['claude_link_target']).resolve(strict=False) != paths['canonical'].resolve(strict=False):
        raise PodInstallPrewriteRefusal('Prior Pod snapshot link target does not resolve to canonical Pod directory', code='invalid_snapshot')
    base_res = {'version': meta['version'], 'receipt_schema': meta['receipt_schema'], 'bundle_digest': meta['bundle_digest'],
                'launcher_digest': meta['launcher_sha256'], 'receipt_sha256': meta['receipt_sha256'],
                'paths': {k: str(v) for k, v in paths.items()}, 'preferences': 'preserved'}
    if norm_attempt is None and guard_check is None and host_gate is None:
        if _matches_snapshot(paths, snap):
            return {'action': 'already_restored', **base_res}
        _check_no_later_edit(paths, snap, allowed_d, allowed_l)

    def _prepare():
        if _matches_snapshot(paths, snap):
            return {'action': 'already_restored', **base_res}, b'', b'', lambda: {}
        _check_no_later_edit(paths, snap, allowed_d, allowed_l)
        dummy_os = {'version': '0.0.0', 'commit': '0' * 40, 'tree': '0' * 40, 'manifest_digest': '0' * 64}
        cur = read_receipt(paths['receipt']) if not meta['present'] else None
        if not meta['present'] and cur is None:
            return None, b'', b'', lambda: {'action': 'restored', **base_res}
        prev = ((cur.get('previous') or {'version': cur['target']['version'], 'digest': cur['target']['digest'], 'schema': cur['schema']})
                if not meta['present'] else {'version': meta['version'], 'digest': meta['bundle_digest'], 'schema': meta['receipt_schema']})
        interim = {'schema': RECEIPT_SCHEMA, 'managed_by': 'os', 'status': 'installing', 'restoring': True, 'previous': prev,
                   'target': (cur['target'] if not meta['present'] else {'version': meta['version'], 'digest': meta['bundle_digest']}),
                   'os_release': ((cur.get('os_release') if not meta['present'] else meta['os_release']) or dummy_os),
                   'launcher_digest': (cur.get('launcher_digest') if not meta['present'] else meta['launcher_sha256']),
                   'updated_at': datetime.now(timezone.utc).isoformat()}
        return None, _json_bytes(interim), (snap['receipt_bytes'] if meta['present'] else b''), lambda: {'action': 'restored', **base_res}

    return _commit_placement(
        paths, files=(snap['files'] if meta['present'] else None), bundle_digest=meta['bundle_digest'],
        link_target=meta['claude_link_target'], launcher_bytes=(snap['launcher_bytes'] if meta['present'] else None),
        launcher_digest=meta['launcher_sha256'], owner_uid=target_uid, proc_root=proc_root,
        stage_prefix='.pod-restore-', prepare_under_lock=_prepare, interrupt_hook=interrupt_hook, phase='restore',
        attempt=norm_attempt, guard_check=guard_check, next_try=next_try, host_gate=host_gate, check_proc=check_proc,
    )


def _write_all_fd(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view: view = view[os.write(fd, view):]

def _read_line_fd(fd: int, *, timeout: float | None = None, limit: int = 65536) -> bytes:
    buf, deadline = bytearray(), (None if timeout is None else time.monotonic() + timeout)
    while True:
        if deadline is not None:
            rem = deadline - time.monotonic()
            if rem <= 0 or not select.select([fd], [], [], rem)[0]: raise PodInstallError('Host handshake timed out')
        chunk = os.read(fd, 1)
        if not chunk: return bytes(buf)
        buf.extend(chunk)
        if len(buf) > limit: raise PodInstallError('Host handshake message exceeded limit')
        if chunk == b'\n': return bytes(buf)

def _make_handshake_gate(fd_in: int, fd_out: int, attempt: dict | None, phase: str, next_try: str) -> Callable[[], dict | None]:
    if fd_in < 3 or fd_out < 3 or fd_in == fd_out: raise PodInstallError('Invalid handshake file descriptors')
    def _gate() -> dict | None:
        try:
            _write_all_fd(fd_out, b'LOCKED\n')
            raw = _read_line_fd(fd_in, timeout=60.0)
            msg = json.loads(raw.decode('utf-8')) if raw else None
        except (OSError, UnicodeError, ValueError) as exc:
            raise PodInstallError(f'Host handshake failed: {exc}') from exc
        if not isinstance(msg, dict): raise PodInstallError('Host handshake aborted or invalid verdict')
        st = msg.get('status')
        if st == 'proceed': return None
        if st == 'superseded': return _superseded(attempt, str(msg.get('reason') or 'Superseded by host guard'), phase=phase)
        if st == 'deferred':
            raise PodInstallDeferred(str(msg.get('reason') or 'Busy'),
                                     state=(DEFER_STATE_RESTORE if phase == 'restore' else DEFER_STATE_PLACE),
                                     blocker=(msg.get('blocker') if isinstance(msg.get('blocker'), dict) else None), next_try=next_try)
        raise PodInstallError(str(msg.get('reason') or 'Host handshake refused placement'))
    return _gate

def _dir_world_traversable(path: Path) -> bool:
    cur = path.resolve()
    while True:
        try:
            mode = cur.stat().st_mode
        except OSError:
            return False
        if not (mode & 0o001):
            return False
        if cur.parent == cur:
            return True
        cur = cur.parent


def _owner_helper_lib_dir(subcmd: str, spec: Mapping[str, object], attempt: Mapping[str, object] | None) -> Path:
    """Choose a root-verified, owner-traversable lib directory matching this module's exact bytes."""
    here = Path(__file__).resolve()
    if os.geteuid() != 0 or _dir_world_traversable(here.parent):
        return here.parent
    want_sha = _sha256(here.read_bytes())
    candidates: list[Path] = []
    if subcmd == 'place' and isinstance(spec.get('release_root'), str):
        candidates.append(Path(spec['release_root']) / 'lib')
    if isinstance(attempt, Mapping) and isinstance(attempt.get('current_release_root'), str):
        candidates.append(Path(attempt['current_release_root']) / 'lib')
    candidates.append(Path('/usr/local/lib/om/lib'))
    for cand in candidates:
        target = cand / here.name
        try:
            st = target.lstat()
            if (not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or (st.st_mode & 0o022)
                    or not _dir_world_traversable(cand)):
                continue
            if _sha256(target.read_bytes()) == want_sha:
                return cand.resolve()
        except OSError:
            continue
    return here.parent


def _run_as_owner(
    subcmd: str, spec: dict[str, object], *, home: Path | None = None, env: Mapping[str, str] | None = None,
    python: Path | None = None, owner_uid: int | None = None, proc_root: Path = Path('/proc'),
    attempt: Mapping[str, object] | None = None, guard_check: Callable[[Mapping[str, object]], str | None] | None = None,
    next_try: str = DEFAULT_NEXT_TRY, timeout: float = 60.0,
) -> dict:
    """Invoke `main()` via `om_core.as_owner` while parent checks `guard_check` and host `/proc` under held locks."""
    phase = 'restore' if subcmd == 'restore' else 'place'
    norm_attempt = _validate_attempt(attempt, phase)
    env_sub = ({k: str(env[k]) for k in _PATH_ENV_KEYS if k in env} if env is not None else ({} if home is not None else None))
    paths, as_root = resolve_paths(home, env=env_sub), (os.geteuid() == 0)
    try: target_uid = (c.uidgid()[0] if home is None and as_root else paths['home'].stat().st_uid) if owner_uid is None else owner_uid
    except OSError as exc: raise PodInstallError(f'Owner home unavailable: {exc}') from exc
    py = Path(getattr(sys, '_base_executable', None) or sys.executable) if python is None else Path(python)
    if not py.is_absolute() or not os.access(py, os.X_OK): raise PodInstallError(f'Python executable unavailable: {py}')
    helper_lib = _owner_helper_lib_dir(subcmd, spec, norm_attempt)
    payload = {**spec, 'home': (str(home) if home is not None else None), 'env': env_sub,
               'owner_uid': owner_uid, 'attempt': norm_attempt, 'next_try': next_try}
    p_r, c_w = os.pipe(); c_r, p_w = os.pipe()
    open_fds, proc = {p_r, c_w, c_r, p_w}, None
    def _close(fd: int) -> None:
        if fd in open_fds:
            open_fds.discard(fd)
            try: os.close(fd)
            except OSError: pass
    try:
        cmd = [str(py), '-I', '-B', '-c',
               'import sys; sys.path.insert(0, sys.argv[1]); import om_pod_install; raise SystemExit(om_pod_install.main(sys.argv[2:]))',
               str(helper_lib), subcmd, json.dumps(payload, sort_keys=True), str(c_r), str(c_w)]
        proc = subprocess.Popen(c.as_owner(cmd), cwd='/', stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                pass_fds=(c_r, c_w), text=True, env=(None if as_root else (dict(os.environ) if env is None else dict(env))))
        _close(c_r); _close(c_w)
        token = _read_line_fd(p_r, timeout=timeout)
        if token == b'LOCKED\n':
            try:
                if guard_check is not None and (sup := guard_check(norm_attempt)): verdict: dict = {'status': 'superseded', 'reason': str(sup)}
                else:
                    _check_host_proc(paths, owner_uid=target_uid, proc_root=proc_root,
                                     exclude_pids=_descendant_pids(proc.pid, proc_root) | {os.getpid()}, resolve_canonical=False)
                    verdict = {'status': 'proceed'}
            except PodInstallDeferred as exc: verdict = {'status': 'deferred', 'reason': exc.reason, 'blocker': exc.blocker}
            except Exception as exc: verdict = {'status': 'error', 'reason': str(exc)}
            try: _write_all_fd(p_w, (json.dumps(verdict, sort_keys=True) + '\n').encode('utf-8'))
            except OSError: pass
            _close(p_w)
        elif token == b'': _close(p_w)
        else: _close(p_w); proc.kill(); proc.communicate(timeout=10); raise PodInstallError('Unexpected host handshake token from owner helper')
        try: out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc: proc.kill(); proc.communicate(timeout=10); raise PodInstallError('Timed out waiting for owner Pod helper') from exc
    except OSError as exc: raise PodInstallError(f'Failed to launch owner Pod helper: {exc}') from exc
    finally:
        for fd in list(open_fds): _close(fd)
        if proc is not None and proc.poll() is None:
            try: proc.kill(); proc.wait(timeout=5)
            except OSError: pass
    try: parsed = json.loads(out) if out.strip() else None
    except ValueError: parsed = None
    if proc.returncode == 0 and isinstance(parsed, dict): return parsed
    if proc.returncode == 3 and isinstance(parsed, dict) and parsed.get('action') == 'deferred':
        raise PodInstallDeferred(str(parsed.get('reason') or 'Busy'),
                                 state=str(parsed.get('state') or (DEFER_STATE_RESTORE if phase == 'restore' else DEFER_STATE_PLACE)),
                                 blocker=(parsed.get('blocker') if isinstance(parsed.get('blocker'), dict) else None),
                                 next_try=str(parsed.get('next_try') or next_try))
    detail = (parsed.get('error') if isinstance(parsed, dict) else None) or err.strip() or out.strip() or f'exit {proc.returncode}'
    if (proc.returncode == 2 and isinstance(parsed, dict) and parsed.get('action') == 'error'
            and parsed.get('prewrite') is True and parsed.get('code') in PREWRITE_REFUSAL_CODES):
        raise PodInstallPrewriteRefusal(f'Owner Pod helper failed: {detail}', code=parsed['code'])
    raise PodInstallError(f'Owner Pod helper failed: {detail}')

def place_as_owner(release_root: Path, *, python: Path | None = None, expected_release_owner_uid: int | None = None, **kw) -> dict:
    """Root-safe wrapper running `place()` via `om_core.as_owner` with host-`/proc` + under-lock guard handshake."""
    return _run_as_owner('place', {'release_root': str(release_root), 'python': (str(python) if python is not None else None),
                                   'expected_release_owner_uid': expected_release_owner_uid}, python=python, **kw)

def restore_as_owner(
    snapshot_dir: Path, *, expected_manifest_sha256: str | None = None, expected_snapshot_uid: int | None = None,
    allowed_current_digests: set[str] | None = None, allowed_current_launchers: set[str] | None = None, **kw,
) -> dict:
    """Root-safe wrapper running `restore_prior()` via `om_core.as_owner` with host-`/proc` + under-lock guard handshake."""
    return _run_as_owner('restore', {'snapshot_dir': str(snapshot_dir), 'expected_manifest_sha256': expected_manifest_sha256,
                                     'expected_snapshot_uid': expected_snapshot_uid, 'allowed_current_digests': sorted(allowed_current_digests or ()),
                                     'allowed_current_launchers': sorted(allowed_current_launchers or ())}, **kw)

def main(argv: list[str] | None = None) -> int:
    """Internal owner-side CLI: `main([cmd, spec_json])` or `main([cmd, spec_json, fd_in, fd_out])`."""
    args = sys.argv[1:] if argv is None else list(argv)
    try:
        if len(args) not in (2, 4) or args[0] not in ('place', 'restore'):
            raise PodInstallError('Usage: om_pod_install (place|restore) SPEC_JSON [HANDSHAKE_IN HANDSHAKE_OUT]')
        cmd_name = args[0]
        try: spec = json.loads(args[1])
        except ValueError as exc: raise PodInstallError(f'Invalid spec JSON: {exc}') from exc
        if not isinstance(spec, dict): raise PodInstallError('Spec JSON must be an object')
        req = {'release_root'} if cmd_name == 'place' else {'snapshot_dir'}
        opt = ({'python', 'expected_release_owner_uid'} if cmd_name == 'place' else {'expected_manifest_sha256', 'expected_snapshot_uid', 'allowed_current_digests', 'allowed_current_launchers'}) | {'home', 'env', 'owner_uid', 'proc_root', 'attempt', 'next_try'}
        try: c.checked_keys(spec, req, opt)
        except ValueError as exc: raise PodInstallError(str(exc)) from exc
        env, next_try = spec.get('env'), str(spec.get('next_try') or DEFAULT_NEXT_TRY)
        if env is not None and (not isinstance(env, dict) or not set(env) <= set(_PATH_ENV_KEYS)): raise PodInstallError('Disallowed keys in env')
        for k in ('home', 'python', 'proc_root'):
            if spec.get(k) is not None and not isinstance(spec[k], str): raise PodInstallError(f'{k} must be a path string')
        norm_att = _validate_attempt(spec.get('attempt'), cmd_name)
        try: fds = (int(args[2]), int(args[3])) if len(args) == 4 else None
        except ValueError as exc: raise PodInstallError('Handshake descriptors must be integers') from exc
        gate = _make_handshake_gate(fds[0], fds[1], norm_att, cmd_name, next_try) if fds is not None else None
        common = {'home': (Path(spec['home']) if spec.get('home') is not None else None), 'env': env, 'owner_uid': spec.get('owner_uid'),
                  'proc_root': Path(spec.get('proc_root') or '/proc'), 'attempt': norm_att, 'next_try': next_try, 'host_gate': gate, 'check_proc': (gate is None)}
        if cmd_name == 'place':
            if not isinstance(spec['release_root'], str): raise PodInstallError('release_root must be a path string')
            res = place(Path(spec['release_root']), python=(Path(spec['python']) if spec.get('python') is not None else None),
                        expected_release_owner_uid=spec.get('expected_release_owner_uid'), **common)
        else:
            if not isinstance(spec['snapshot_dir'], str): raise PodInstallError('snapshot_dir must be a path string')
            digs, lnch = spec.get('allowed_current_digests') or [], spec.get('allowed_current_launchers') or []
            if not isinstance(digs, list) or not isinstance(lnch, list): raise PodInstallError('allowed lists must be arrays')
            res = restore_prior(Path(spec['snapshot_dir']), expected_manifest_sha256=spec.get('expected_manifest_sha256'),
                                expected_snapshot_uid=spec.get('expected_snapshot_uid'), allowed_current_digests=set(digs), allowed_current_launchers=set(lnch), **common)
        print(json.dumps(res, sort_keys=True)); return 0
    except PodInstallDeferred as exc: print(json.dumps(exc.to_dict(), sort_keys=True)); return 3
    except PodInstallPrewriteRefusal as exc:
        print(json.dumps({'action': 'error', 'error': str(exc), 'code': exc.code, 'prewrite': True, 'written': False}, sort_keys=True)); return 2
    except PodInstallError as exc:
        print(json.dumps({'action': 'error', 'error': str(exc), 'code': None, 'prewrite': False, 'written': None}, sort_keys=True)); return 2

if __name__ == '__main__': raise SystemExit(main())
