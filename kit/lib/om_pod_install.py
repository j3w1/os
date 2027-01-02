"""Offline verified placement and owned-only repair of Pod from an installed OS release (activation off)."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import fcntl, hashlib, json, os, re, shlex, shutil, stat, subprocess, sys, tempfile, time
from pathlib import Path

import om_core as c
import om_install
import om_toolchain as tc

RECEIPT_SCHEMA, LEGACY_RECEIPT_SCHEMA = 'os-pod-install/v1', 'pod-install/v1'
LAUNCHER_MARKER, OS_REPAIR = '# os-pod-launcher/v1', 'sudo omctl host update apply'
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
_POD_CANDIDATE_RE = re.compile(r'^(?:python(?:\d+(?:\.\d+)*)?|pod|sh|dash|bash)$')
_DFLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FFLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


class PodInstallError(ValueError):
    """Refused placement or repair input/state; nothing was promoted."""


class PodInstallDeferred(PodInstallError):
    """Conflicting active caller or uncertain handoff; nothing was changed."""


def resolve_paths(home: Path | None = None, *, env: Mapping[str, str] | None = None) -> dict[str, Path]:
    mapping = os.environ if env is None else env
    base = c.HOME if home is None else Path(home)
    if not base.is_absolute():
        raise PodInstallError('Owner home must be an absolute path')
    os_env = c.env_values() if base == c.HOME else {}

    def env_dir(name: str, fallback: Path) -> Path:
        raw = mapping.get(name)
        if raw is None:
            return Path(os_env[name]) if name in ('CLAUDE_CONFIG_DIR', 'XDG_DATA_HOME') and name in os_env else fallback
        p = Path(raw)
        if not raw or len(raw) > 4096 or '\x00' in raw or not p.is_absolute() or (p.exists() and not p.is_dir()):
            raise PodInstallError(f'{name} must be an absolute directory path')
        if name in ('CLAUDE_CONFIG_DIR', 'XDG_DATA_HOME') and name in os_env and p != Path(os_env[name]):
            raise PodInstallError(f'{name} disagrees with OS value {os_env[name]}')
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
        raise PodInstallError(f'Refuse redirected or missing home: {home}')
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
                raise PodInstallError(f'Refuse redirected path: {cur}')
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
        raise PodInstallError(f'Unsafe or oversized file ({err}): {path}')
    return data


def _walk_pod_tree(
    root: Path, *, strict_modes: bool = True, allowed_names: set[str] | None = None, require_entries: bool = True,
) -> dict[str, tuple[bytes, int]]:
    try:
        st = os.lstat(root)
    except OSError as exc:
        raise PodInstallError(f'Pod directory unavailable: {root}') from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise PodInstallError(f'Refuse redirected or non-directory Pod root: {root}')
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
                            raise PodInstallError(f'Refuse symlink or oversized Pod directory at {rel}')
                        if stat.S_ISDIR(est.st_mode):
                            if entry.name == '__pycache__':
                                continue
                            if rel.count('/') >= 8 or (allowed_dirs is not None and rel not in allowed_dirs):
                                raise PodInstallError(f'Refuse foreign or deep directory in Pod tree: {rel}')
                            pending.append((rel + '/', os.open(entry.name, _DFLAGS, dir_fd=fd)))
                            continue
                        if not stat.S_ISREG(est.st_mode) or not tc.pod_bundle_name(rel) or (allowed_names is not None and rel not in allowed_names):
                            raise PodInstallError(f'Refuse foreign or non-regular entry in Pod tree: {rel}')
                        mode = stat.S_IMODE(est.st_mode)
                        if strict_modes and (est.st_mode & 0o7000 or mode & 0o022
                                             or (rel != 'scripts/pod.py' and (mode & 0o111))):
                            raise PodInstallError(f'Unsafe or unexpected mode on {rel}: {oct(mode)}')
                        data, err = c.read_regular_file(fd, entry.name, 2 * 1024 * 1024)
                        if err is not None or data is None or (total := total + len(data)) > 32 * 1024 * 1024:
                            raise PodInstallError(f'Unsafe or oversized Pod file ({err or "total"}): {rel}')
                        out[rel] = (data, 0o755 if rel == 'scripts/pod.py' else 0o644)
            finally:
                os.close(fd)
    finally:
        for _, fd in pending:
            os.close(fd)
    if require_entries and not REQUIRED_ENTRIES <= set(out):
        raise PodInstallError('Incomplete Pod bundle (missing ' + ', '.join(sorted(REQUIRED_ENTRIES - set(out))) + ')')
    return out


def _valid_os_release(value: object) -> bool:
    return (isinstance(value, dict) and bool(_VER_RE.fullmatch(str(value.get('version', ''))))
            and all(_SHA1_RE.fullmatch(str(value.get(k, ''))) for k in ('commit', 'tree'))
            and bool(_SHA256_RE.fullmatch(str(value.get('manifest_digest', '')))))


def read_receipt(path: Path) -> dict | None:
    if path.is_symlink():
        raise PodInstallError(f'Installation receipt is redirected: {path}')
    if not path.exists():
        return None
    try:
        value = json.loads(_read_regular_nofollow(path).decode('utf-8'))
    except (OSError, UnicodeError, ValueError, PodInstallError) as exc:
        raise PodInstallError(f'Installation receipt is unreadable: {exc}') from exc
    if not isinstance(value, dict):
        raise PodInstallError('Installation receipt has an unsupported schema')
    target, prev, schema = value.get('target'), value.get('previous'), value.get('schema')
    ok = (schema == LEGACY_RECEIPT_SCHEMA
          or (schema == RECEIPT_SCHEMA and value.get('managed_by') == 'os'
              and _valid_os_release(value.get('os_release'))))
    if (not ok or value.get('status') not in ('installing', 'installed')
            or not isinstance(target, dict) or not _VER_RE.fullmatch(str(target.get('version', '')))
            or not _SHA256_RE.fullmatch(str(target.get('digest', '')))
            or (prev is not None and (not isinstance(prev, dict)
                                      or not _SHA256_RE.fullmatch(str(prev.get('digest', '')))))):
        raise PodInstallError('Installation receipt has an unsupported schema')
    return value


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
        raise PodInstallError(f'Release root must be a real directory: {root}')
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
        raise PodInstallError(f'Unverified installed release input: {exc}') from exc
    if not isinstance(meta, dict) or meta.get('schema_version') != 1 or meta.get('version') != ver:
        raise PodInstallError('Unverified installed release identity')
    os_rel = {'version': ver, 'commit': str(meta.get('source_commit') or ''),
              'tree': str(meta.get('source_tree') or ''), 'manifest_digest': str(meta.get('manifest_digest') or '')}
    if not _valid_os_release(os_rel):
        raise PodInstallError('Release identity is incomplete (requires version, commit, tree and manifest digest)')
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
        raise PodInstallError(f'Refuse foreign canonical skill path: {canonical}')
    if (claude_link.exists() or claude_link.is_symlink()) and (
        not claude_link.is_symlink() or claude_link.resolve(strict=False) != canonical.resolve(strict=False)
    ):
        raise PodInstallError(f'Refuse foreign Claude skill path: {claude_link}')
    known = {launcher_digest} | ({receipt['launcher_digest']} if receipt and isinstance(receipt.get('launcher_digest'), str) else set())
    lstate = _launcher_state(launcher, known)
    if lstate not in ('missing', 'owned'):
        raise PodInstallError(f'Refuse foreign or redirected Pod launcher: {launcher}')
    if receipt is None:
        if canonical.exists() or claude_link.is_symlink() or lstate != 'missing':
            raise PodInstallError('Refuse unowned or foreign Pod files without a verified receipt')
        return 'installed', None
    if receipt['schema'] == LEGACY_RECEIPT_SCHEMA:
        actual = _optional_digest(canonical) if canonical.is_dir() else None
        if receipt['status'] != 'installed' or actual != receipt['target']['digest'] or lstate != 'owned' or not claude_link.is_symlink():
            raise PodInstallError('Refuse repair of unverified standalone Pod placement; only verified owned placements may be repaired')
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
        raise PodInstallError(f'Refuse redirected lock file: {path}')
    flags = (os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC) if create else _FFLAGS
    try:
        fd = os.open(path, flags, 0o600)
    except FileNotFoundError:
        if not create:
            return None
        raise
    except OSError as exc:
        raise PodInstallDeferred(f'Uncertain handoff: cannot access {label}: {exc}') from exc
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise PodInstallDeferred(f'Busy: active process holds {label}') from None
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


def _check_active_callers(paths: dict[str, Path], *, owner_uid: int, proc_root: Path = Path('/proc')) -> None:
    for sub, pat in (('objectives', '*/*.jsonl'), ('run-locks', '*.lock')):
        folder = paths['state'] / sub
        if folder.is_symlink():
            raise PodInstallError(f'Refuse redirected Pod state directory: {folder}')
        for path in sorted(folder.glob(pat)) if folder.is_dir() else ():
            if path.parent != folder and path.parent.is_symlink():
                raise PodInstallError(f'Refuse redirected Pod state directory: {path.parent}')
            _lock_exclusive(path, path.name)
    if not proc_root.is_dir():
        raise PodInstallDeferred(f'Uncertain handoff: process table unavailable at {proc_root}')
    targets = {str(paths['canonical']), str(paths['claude_link']), str(paths['launcher']), str(paths['runtime_lock'])}
    if paths['canonical'].exists():
        targets.add(str(paths['canonical'].resolve(strict=False)))
    self_pid, matches = str(os.getpid()), lambda text: any(text == t or text.startswith(t + '/') or t in text for t in targets)
    try:
        entries = list(proc_root.iterdir())
    except OSError as exc:
        raise PodInstallDeferred(f'Uncertain handoff: cannot list {proc_root}: {exc}') from exc
    for pid_dir in entries:
        if not pid_dir.name.isdigit() or pid_dir.name == self_pid:
            continue
        try:
            if pid_dir.stat().st_uid != owner_uid or _proc_exited(pid_dir):
                continue
            argv = [p.decode('utf-8', 'replace') for p in (pid_dir / 'cmdline').read_bytes().split(b'\x00') if p]
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError as exc:
            if _proc_exited(pid_dir):
                continue
            raise PodInstallDeferred(f'Uncertain handoff: owner process {pid_dir.name} unreadable: {exc}') from exc
        if any(matches(arg) for arg in argv):
            raise PodInstallDeferred(f'Busy: active Pod process {pid_dir.name} matches target path')
        try:
            comm = (pid_dir / 'comm').read_text(encoding='utf-8', errors='replace').strip()
        except OSError:
            comm = ''
        candidate = not argv or bool(_POD_CANDIDATE_RE.fullmatch(comm) or _POD_CANDIDATE_RE.fullmatch(Path(argv[0]).name))
        for probe in ('cwd', 'fd', 'maps'):
            item = pid_dir / probe
            try:
                if probe == 'cwd' and matches(os.readlink(item)):
                    raise PodInstallDeferred(f'Busy: process {pid_dir.name} cwd is inside Pod')
                if probe == 'fd':
                    for fde in item.iterdir():
                        try:
                            if matches(os.readlink(fde)):
                                raise PodInstallDeferred(f'Busy: process {pid_dir.name} holds open Pod file')
                        except (FileNotFoundError, ProcessLookupError):
                            continue
                elif probe == 'maps' and matches(item.read_text(encoding='utf-8', errors='replace')):
                    raise PodInstallDeferred(f'Busy: process {pid_dir.name} maps Pod path')
            except (FileNotFoundError, ProcessLookupError):
                continue
            except OSError as exc:
                if candidate:
                    time.sleep(0.01)
                    if _proc_exited(pid_dir):
                        break
                    raise PodInstallDeferred(f'Uncertain handoff: owner Pod-candidate {pid_dir.name} ({probe}) unreadable: {exc}') from exc


def _run_isolated(python: Path, parent_dir: Path, program: str, *args: str, env: Mapping[str, str]) -> subprocess.CompletedProcess:
    cmd = [str(python), '-I', '-B', '-c', 'import sys\nsys.path.insert(0, sys.argv[1])\n' + program, str(parent_dir), *args]
    return subprocess.run(cmd, cwd='/', env=dict(env), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)


def _result(action: str, verified: dict, paths: dict[str, Path], launcher_digest: str, receipt: dict, prefs: str) -> dict:
    return {'action': action, 'version': verified['version'], 'bundle_digest': verified['bundle_digest'],
            'os_release': verified['os_release'], 'upstream': verified['upstream'], 'previous': receipt.get('previous'),
            'launcher_digest': launcher_digest, 'files': sorted(verified['files']), 'receipt': receipt,
            'paths': {k: str(v) for k, v in paths.items()}, 'lock_boundaries': dict(LOCK_BOUNDARIES), 'preferences': prefs}


def place(
    release_root: Path, *, home: Path | None = None, env: Mapping[str, str] | None = None,
    python: Path | None = None, expected_release_owner_uid: int | None = None,
    owner_uid: int | None = None, proc_root: Path = Path('/proc'),
) -> dict:
    """Place, upgrade, repeat or repair Pod offline from a verified installed OS release."""
    if os.geteuid() == 0:
        raise PodInstallError('Pod placement must run as the owner, never as root')
    verified = verify_release_source(release_root, expected_owner_uid=expected_release_owner_uid)
    paths = resolve_paths(home, env=os.environ if env is None else env)
    _refuse_redirected(paths)
    py = Path(getattr(sys, '_base_executable', None) or sys.executable) if python is None else Path(python)
    if not py.is_absolute() or not os.access(py, os.X_OK):
        raise PodInstallError(f'Python executable unavailable: {py}')
    launcher_bytes = launcher_template(py, paths['canonical'])
    launcher_digest = hashlib.sha256(launcher_bytes).hexdigest()
    action, prior = _classify_existing(paths, verified, launcher_digest)
    if action == 'current':
        return _result('current', verified, paths, launcher_digest, prior, 'kept')
    target_uid = paths['home'].stat().st_uid if owner_uid is None else owner_uid
    for key in ('install_lock', 'runtime_lock'):
        if paths[key].exists():
            _lock_exclusive(paths[key], paths[key].name)
    _check_active_callers(paths, owner_uid=target_uid, proc_root=proc_root)
    # Stage and validate BEFORE acquiring `.runtime.lock` exclusively (prevents self-deadlock).
    paths['canonical'].parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    stage_root = Path(tempfile.mkdtemp(prefix='.pod-stage-', dir=paths['canonical'].parent))
    install_fd = runtime_fd = None
    try:
        stage_pod = stage_root / 'pod'
        stage_pod.mkdir(mode=0o755)
        for rel, (data, mode) in sorted(verified['files'].items()):
            dest = stage_pod / rel
            dest.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
            with os.fdopen(os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode), 'wb') as stream:
                stream.write(data)
            os.chmod(dest, mode)
        om_install.fsync_tree(stage_pod)
        if _optional_digest(stage_pod) != verified['bundle_digest']:
            raise PodInstallError('Staged Pod bundle digest mismatch')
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
            raise PodInstallError('Staged Pod validation failed: ' + (val.stderr or val.stdout).strip()[:300])
        default_prefs = val.stdout.encode('utf-8')
        paths['data'].mkdir(parents=True, exist_ok=True, mode=0o700)
        install_fd = _lock_exclusive(paths['install_lock'], '.install.lock', create=True)
        action, prior = _classify_existing(paths, verified, launcher_digest)
        if action == 'current':
            return _result('current', verified, paths, launcher_digest, prior, 'kept')
        runtime_fd = _lock_exclusive(paths['runtime_lock'], '.runtime.lock', create=True)
        _check_active_callers(paths, owner_uid=target_uid, proc_root=proc_root)
        # Critical section: pure filesystem mutations only; zero child subprocesses importing `pod`.
        prev = ({'version': prior['target']['version'], 'digest': prior['target']['digest'], 'schema': prior['schema']}
                if prior and prior.get('status') == 'installed' else (prior.get('previous') if prior else None))
        first = prior is None or (prior.get('status') == 'installing' and (prior.get('first') is True or prior.get('previous') is None))
        record = {
            'schema': RECEIPT_SCHEMA, 'managed_by': 'os', 'status': 'installing', 'previous': prev,
            'target': {'version': verified['version'], 'digest': verified['bundle_digest']},
            'os_release': verified['os_release'], 'upstream': verified['upstream'], **({'first': True} if first else {}),
            'canonical': str(paths['canonical']), 'claude_link': str(paths['claude_link']),
            'launcher': str(paths['launcher']), 'launcher_digest': launcher_digest,
            'updated_at': datetime.now(timezone.utc).isoformat(),
        }
        _atomic_bytes(paths['receipt'], (json.dumps(record, sort_keys=True, indent=2) + '\n').encode(), mode=0o600)
        if paths['canonical'].exists():
            om_install.exchange_dirs(stage_pod, paths['canonical'])
            shutil.rmtree(stage_pod, ignore_errors=True)
        else:
            os.rename(stage_pod, paths['canonical'])
        om_install.fsync_directory(paths['canonical'].parent)
        _atomic_symlink(paths['claude_link'], os.path.relpath(paths['canonical'], paths['claude_link'].parent))
        _atomic_bytes(paths['launcher'], launcher_bytes, mode=0o755)
        cfg, prefs_created = paths['config'] / 'config.yaml', False
        if first and not cfg.exists() and not cfg.is_symlink():
            _atomic_bytes(cfg, default_prefs, mode=0o600)
            prefs_created = True
        if (_optional_digest(paths['canonical']) != verified['bundle_digest']
                or not paths['claude_link'].is_symlink()
                or paths['claude_link'].resolve(strict=False) != paths['canonical'].resolve(strict=False)
                or _launcher_state(paths['launcher'], {launcher_digest}) != 'owned'):
            raise PodInstallError('Placed Pod verification failed after swap')
        record['status'] = 'installed'
        record.pop('first', None)
        _atomic_bytes(paths['receipt'], (json.dumps(record, sort_keys=True, indent=2) + '\n').encode(), mode=0o600)
    finally:
        for fd in (runtime_fd, install_fd):
            if fd is not None:
                os.close(fd)
        shutil.rmtree(stage_root, ignore_errors=True)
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
            prefs = 'created' if prefs_created else ('kept' if json.loads(rb.stdout).get('status') == 'ok' else 'invalid')
        except ValueError as exc:
            raise PodInstallError('Placed bundle returned invalid preferences report') from exc
    return _result(action, verified, paths, launcher_digest, record, prefs)
