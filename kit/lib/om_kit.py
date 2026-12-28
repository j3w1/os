"""`omctl host update`: plan, apply, status and the integrity check of the installed tree.

`update apply` is the release transaction (om_release): source, generated
configuration and staged Orca policy, never a package transaction or a restart.
Machine maintenance is composed only on request, by part: `--system` (Arch and the
developer tools, Orca keeps running), `--orca` (Orca itself, asks DRAINED) or `--all`.
Installed OS verifies the published archive and build proof before handover.

On legacy hosts, root never runs or installs the checkout's working tree (#62 F-1): it hands
over to a protected, root-owned copy of one exact commit, the one GitHub names as main
or the one the owner typed.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager, nullcontext, suppress
import fcntl
import hashlib
import io
import json
import os
import pathlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time

from om_core import HOME, INSTALLED, MANIFEST_FILE, OWNER, RELEASE_FILE, VAR, atomic, iso_now, object_id

INSTALL_FILES = VAR / 'install-files.json'
# The account that must own the installed tree and its release record. Root, because an
# account that could write either could make the machine claim to be running a release it
# is not, and the installed source is what every other check is measured against.
INSTALLED_OWNER = 0


def source_root() -> pathlib.Path:
    """Where the reviewed checkout lives.

    Installing must run the checkout's own code: the installed tree refuses to
    install over itself.
    """
    env = os.environ.get('OM_KIT_SOURCE')
    return pathlib.Path(env).expanduser() if env else pathlib.Path('/home/j3w1/dev/os')


# ---------- installed release identity ----------

def installed_release(root: pathlib.Path | None = None) -> dict:
    """What the installed tree says it is, or why that answer cannot be trusted.

    The canonical checkout is never consulted. An installed tree that cannot prove its own
    identity says so, and `version` stays None: reading a checkout to answer "what is
    installed" is exactly how this machine came to report a release it was not running.

    state is one of ok, missing, malformed or unsafe.
    """
    # Resolved here, not as a default argument: a default binds the module constant once, at
    # import, which would quietly ignore a caller that repointed it.
    root = INSTALLED if root is None else pathlib.Path(root)
    path = root / RELEASE_FILE
    blank = {'state': 'missing', 'version': None, 'source_commit': None, 'source_tree': None,
             'manifest_digest': None, 'schema_version': None, 'path': str(path), 'detail': None}
    try:
        # Every probe of the path is inside the guard, the symlink test included: it reads
        # the same metadata as the others, so an unreadable path fails there first and an
        # exception escaping here would take down the caller this function exists to inform.
        if path.is_symlink():
            return {**blank, 'state': 'unsafe', 'detail': 'the release record is a symlink'}
        readable = path.is_file()
        info = path.stat() if readable else None
    except OSError as exc:
        return {**blank, 'state': 'unsafe', 'detail': 'cannot inspect the release record: ' + str(exc)}
    if not readable:
        return {**blank, 'detail': 'no release record at ' + str(path)
                + '; the tree was not installed by omctl host update apply or install.sh, '
                  'or the path is unreadable'}
    if info.st_uid != INSTALLED_OWNER or info.st_mode & 0o022:
        return {**blank, 'state': 'unsafe',
                'detail': 'the release record is not owned by uid ' + str(INSTALLED_OWNER)
                          + ' or is writable by group or other'}
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        return {**blank, 'state': 'malformed', 'detail': str(exc)}
    version = data.get('version') if isinstance(data, dict) else None
    if not isinstance(version, str) or not version.strip():
        return {**blank, 'state': 'malformed', 'detail': 'the release record names no version'}
    return {'state': 'ok', 'version': version.strip(),
            'source_commit': data.get('source_commit'), 'source_tree': data.get('source_tree'),
            'manifest_digest': data.get('manifest_digest'),
            'schema_version': data.get('schema_version'), 'path': str(path), 'detail': None}


def uses_releases() -> bool:
    """Only installed OS releases use the public catalog in the background collector."""
    installed = installed_release()
    return installed.get('state') == 'ok' and str(installed.get('version')).startswith('0.')


def release_host() -> bool:
    """A damaged release record must not switch an installed OS back to Git."""
    installed = installed_release()
    return not (installed.get('state') == 'ok'
                and re.fullmatch(r'[1-5]\.[0-9]{1,4}\.[0-9]{1,4}', str(installed.get('version'))))


def published_source() -> dict:
    """Status reads only public metadata. The install and verification paths remain separate."""
    try:
        return dict(_select_github_release(), kind='release', state='ok')
    except (OSError, ValueError):
        return dict(kind='release', state='not checked', version=None, commit=None)


def source_state(root: pathlib.Path | None = None) -> dict:
    """What the canonical checkout is, independently of what is installed.

    Reported beside the installed release, never in place of it. `clean` is None when the
    question cannot be answered, which is not the same as a clean tree.
    """
    import om_core as c
    root = source_root() if root is None else pathlib.Path(root)
    out = {'path': str(root), 'version': None, 'clean': None, 'head': None, 'tree': None,
           'manifest_digest': None, 'state': 'missing', 'kind': None}
    if not root.is_dir():
        return out
    out['state'] = 'ok'
    # A release archive has a manifest but no Git history.
    out['kind'] = 'git' if (root / '.git').exists() else 'archive'
    version_file = root / 'VERSION'
    if version_file.is_file():
        out['version'] = version_file.read_text().strip() or None
    sums = root / 'SHA256SUMS'
    if sums.is_file():
        out['manifest_digest'] = hashlib.sha256(sums.read_bytes()).hexdigest()
    for key, rev in (('head', 'HEAD'), ('tree', 'HEAD^{tree}')):
        rc, text = c.capture(c.as_owner(['git', '-C', str(root), 'rev-parse', '--verify',
                                         '--end-of-options', rev]))
        out[key] = object_id(text) if rc == 0 else None
    try:
        rc, dirty = c.capture(c.as_owner(['git', '-C', str(root), 'status', '--porcelain']))
    except UnicodeDecodeError:
        return out  # Git can emit arbitrary path bytes. Keep the checkout identity and leave cleanliness unknown.
    out['clean'] = (not dirty.strip()) if rc == 0 else None
    return out


def relation(installed: dict, source: dict) -> str:
    """How the canonical source stands to the installed release.

    Decided on object identity, never on matching VERSION strings: two trees that name
    the same version can still differ. The direction matters too, so an older or
    diverged checkout is never reported as a pending update.
    """
    import om_core as c
    if installed.get('state') != 'ok' or source.get('state') != 'ok':
        return 'unknown'
    if source.get('kind') == 'release':
        was, new = c.os_version_key(installed.get('version')), c.os_version_key(source.get('version'))
        if not was or not new or not SHA1.fullmatch(str(installed.get('source_commit'))):
            return 'unknown'
        if was == new:
            return 'matches' if installed['source_commit'] == source['commit'] else 'divergent'
        return 'ahead' if new > was else 'behind'
    def committed_match():
        if source.get('kind') == 'archive':
            return 'matches-release-archive'
        if source.get('clean') is None:
            return 'matches-worktree-unverified'
        return 'matches' if source['clean'] else 'matches-head-dirty-worktree'
    known = installed.get('source_tree') and source.get('tree')
    if known and installed['source_tree'] == source['tree']:
        return committed_match()
    if not known:
        digests = installed.get('manifest_digest') and source.get('manifest_digest')
        if digests and installed['manifest_digest'] == source['manifest_digest']:
            return committed_match()
        return 'unknown'
    installed_commit, head = installed.get('source_commit'), source.get('head')
    if not (installed_commit and head):
        return 'divergent'
    root = source.get('path')
    # `merge-base --is-ancestor` answers 0 for yes and 1 for no. Anything else is the probe
    # failing to answer, which is not the same as the two commits having diverged.
    ancestor = c.capture(c.as_owner(['git', '-C', root, 'merge-base', '--is-ancestor',
                                     installed_commit, head]))[0]
    descendant = c.capture(c.as_owner(['git', '-C', root, 'merge-base', '--is-ancestor',
                                       head, installed_commit]))[0]
    if ancestor not in (0, 1) or descendant not in (0, 1):
        return 'unknown'
    if ancestor == 0 and descendant == 1:
        return 'ahead'
    if descendant == 0 and ancestor == 1:
        return 'behind'
    if ancestor == 1 and descendant == 1:
        return 'divergent'
    return 'unknown'


# ---------- integrity ----------

def integrity(root: pathlib.Path | None = None):
    """(failures, partial) for the installed tree and the generated configuration.

    `partial` means the caller could not read root-only metadata — an honest
    'not inspected', never a pass.
    """
    root = INSTALLED if root is None else pathlib.Path(root)
    fail, partial = [], False
    for p in root.rglob('*'):
        if p.is_file() and '__pycache__' not in p.parts:
            st = p.stat()
            if st.st_uid != INSTALLED_OWNER or st.st_mode & 0o022:
                fail.append('Mutable installed source: ' + str(p))
    manifest = root / MANIFEST_FILE
    if manifest.exists():
        expected = json.loads(manifest.read_text())
        for p in root.rglob('*'):
            if (p.is_file() and '__pycache__' not in p.parts and p != manifest
                    and str(p.relative_to(root)) not in expected):
                fail.append('Unlisted installed source: ' + str(p.relative_to(root)))
        for rel, sha in expected.items():
            p = root / rel
            if not p.is_file() or hashlib.sha256(p.read_bytes()).hexdigest() != sha:
                fail.append('Installed source drift: ' + rel)
    else:
        fail.append('Installed source manifest missing.')
    if INSTALL_FILES.exists():
        from om_install import RETIRED_DOCKER_DAEMON
        from omctl.cli import detect_role
        try:
            for fn, sha in json.loads(INSTALL_FILES.read_text()).items():
                p = pathlib.Path(fn)
                if ((fn == RETIRED_DOCKER_DAEMON and detect_role() == 'dev') or not p.is_file()
                        or hashlib.sha256(p.read_bytes()).hexdigest() != sha):
                    fail.append('Managed configuration changed: ' + fn)
        except PermissionError:
            partial = True
    return fail, partial


def integrity_main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog='omctl host update integrity', description=(
        'Inspect canonical installation and managed configuration drift, without changing it.'))
    ap.parse_args(argv)
    fail, partial = integrity()
    from omctl.cli import detect_role
    if detect_role() == 'dev' and (INSTALLED / 'templates/toolchain.json').is_file():
        from om_machine_update import pinned_agy_problem
        from om_toolchain import pins
        try:
            problem = pinned_agy_problem(pins(INSTALLED))
        except (OSError, ValueError, AttributeError):
            problem = 'Cannot read the reviewed agy pin from installed toolchain.json.'
        if problem:
            fail.append(problem)
    from omctl.style import echo
    if partial:
        echo('NOT_TESTED: rerun with sudo to inspect root-only generated-file metadata.')
    echo('\n'.join('FAIL ' + x for x in fail) if fail else
          ('PARTIAL source checked; root-only configuration metadata not inspected.' if partial
           else 'PASS installed source and managed configuration checked.'))
    return 2 if fail else 1 if partial else 0


# ---------- lifecycle status ----------

def status_main(argv=None, here: pathlib.Path = INSTALLED, role: str | None = None) -> int:
    """Compare an installed OS release to GitHub, or inspect the selected local source."""
    ap = argparse.ArgumentParser(prog='omctl host update status')
    ap.add_argument('--json', action='store_true')
    a = ap.parse_args(argv)
    import om_release
    m = om_release.status_model(here, role=role)
    code = om_release.status_exit(m)
    if (role or m.get('role')) == 'dev':
        from om_release_jobs import status
        m['detached_jobs'] = status(('install',))
    if a.json:
        from omctl import model
        print(model.dumps(model.envelope(model.Result(status=model.WARN if code else model.OK, data=m), 'update status')))
    else:
        from omctl import style
        print(om_release.render_status(m, style.stdout()))
        for job in m.get('detached_jobs', []):
            print(f"Detached install {job['id']} {job['state']} at {job['step']}. Log {job['log']}")
            if job.get('mail'):
                print('  Completion mail ' + job['mail'])
            if job.get('retry'):
                print('  Resume with ' + job['retry'])
    return code


# ---------- protected release sources (#62 F-1) ----------

#: The copies root installs from on dev: fresh, root-owned, one exact commit each, with a
#: record beside each tree (source.json) that names the commit and how it was chosen.
PROTECTED = VAR / 'release-src'
#: Who must own them and their records. Tests repoint it to themselves.
PROTECTED_OWNER = 0
RECORD_NAME = 'source.json'
#: GitHub's own answer for this branch is the commit root installs without asking.
UPSTREAM = 'https://github.com/j3w1/os'
UPSTREAM_REF = 'refs/heads/main'
#: Older trees go at the next copy, but never one young enough to be installing still.
KEEP_TREES = 3
PRUNE_AFTER_S = 6 * 3600
#: The GitHub lookup reaches the internet, never the LAN, the tailnet or local services.
LOCAL_NETWORKS = ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '100.64.0.0/10', '169.254.0.0/16',
                  '127.0.0.0/8', '::1/128', 'fc00::/7', 'fe80::/10')
SHA1 = re.compile(r'[0-9a-f]{40}\Z')
TREE_NAME = re.compile(r'([0-9a-f]{12})-([0-9]+)\Z')
RELEASE_REPO = 'j3w1/os'
RELEASE_WORKFLOW = RELEASE_REPO + '/.github/workflows/cut-release.yml'
RELEASE_TAGS = 'refs/tags/v0.6.*'
RELEASE_TAG_RE = re.compile(r'v(0\.6\.(?:0|[1-9][0-9]{0,3}))\Z')
ASSET_DIGEST_RE = re.compile(r'sha256:([0-9a-f]{64})\Z')
#: A tag line of `git ls-remote`. Names that Git itself forbids do not match.
TAG_ROW = re.compile(r'([0-9a-f]{40})\trefs/tags/(?!.*(?:\.\.|@\{|//|/\.|\.lock(?:/|\Z)|[./]\Z))'
                     r'([^\x00-\x20\x7f~^:?*\\\[]+)(?:\^\{\})?\Z')


def _reader_root() -> bool:
    """Whether git reads go through confined units (root) or run in this process's own
    rights (an unprivileged run, which gains nothing a worker does not already have)."""
    return os.geteuid() == 0


def _run_bytes(argv, data=b'', timeout=600):
    return subprocess.run(argv, input=data, capture_output=True, timeout=timeout)


def read_commit(repo, rev='HEAD', *, run=None, as_root=None) -> tuple[str, bytes]:
    """(id, raw commit object) that `rev` names in `repo`, from the confined object reader,
    re-hashed here. Refs are a worker's to move, so this says which commit the checkout
    points at, never that anyone reviewed it; the bytes are that commit's own."""
    import om_protected_tree as pt
    as_root = _reader_root() if as_root is None else as_root
    p = (run or _run_bytes)(pt.reader_argv(pathlib.Path(repo), as_root=as_root), (rev + '^{commit}\n').encode())
    if getattr(p, 'returncode', 1) != 0:
        raise pt.Unverified('the object reader failed (exit ' + str(getattr(p, 'returncode', '?')) + ')')
    header = p.stdout.split(b'\n', 1)[0].decode('ascii', 'replace').split(' ')
    if len(header) != 3 or not SHA1.fullmatch(header[0]) or header[1] != 'commit':
        raise pt.Unverified(rev + ' names no commit')
    return header[0], pt.parse_batch(p.stdout, [header[0]])[header[0]][1]


def commit_subject(data: bytes) -> str:
    message = data.partition(b'\n\n')[2].split(b'\n', 1)[0].decode('utf-8', 'replace')
    return ''.join(ch for ch in message if ch.isprintable())[:100]


def github_argv(as_root: bool, ref: str = UPSTREAM_REF) -> list[str]:
    """`git ls-remote` of one GitHub ref (main unless named) with nothing a worker can write in the way: no system
    or global git configuration, no repository, https only, no redirects, and the owner's
    gh login as the only credential. As root it runs as the owner in a confined unit: no new
    privileges, nothing writable, no route to local networks. The answer comes over TLS
    from GitHub; a planted gh or git setting can make it fail, never change it."""
    env = ['GIT_CONFIG_NOSYSTEM=1', 'GIT_CONFIG_GLOBAL=/dev/null', 'GIT_TERMINAL_PROMPT=0', 'HOME=' + str(HOME),
           'GH_CONFIG_DIR=' + str(HOME / '.config/gh'), 'GH_PROMPT_DISABLED=1', 'GH_NO_UPDATE_NOTIFIER=1',
           'PATH=/usr/bin', 'LC_ALL=C']
    git = ['/usr/bin/git', '-c', 'credential.helper=', '-c', 'credential.helper=!/usr/bin/gh auth git-credential',
           '-c', 'protocol.allow=never', '-c', 'protocol.https.allow=always', '-c', 'http.followRedirects=false',
           'ls-remote', '--exit-code', UPSTREAM, ref]
    if not as_root:
        return ['/usr/bin/env', '-i', *env, *git]
    props = ['NoNewPrivileges=yes', 'ProtectSystem=strict', 'ProtectHome=read-only', 'PrivateTmp=yes',
             'PrivateDevices=yes', 'CapabilityBoundingSet=', 'RestrictSUIDSGID=yes', 'LockPersonality=yes',
             'WorkingDirectory=/', 'InaccessiblePaths=-/run/dbus -/run/user -/root -' + str(HOME / '.ssh'),
             'IPAddressAllow=127.0.0.53', 'IPAddressDeny=' + ' '.join(LOCAL_NETWORKS), 'RuntimeMaxSec=60',
             'MemoryMax=512M']
    return (['systemd-run', '--quiet', '--collect', '--wait', '--pipe', '--service-type=exec',
             '--expand-environment=no', '--uid=' + OWNER, '--gid=' + OWNER]
            + ['--property=' + p for p in props] + ['--setenv=' + e for e in env] + ['--', *git])


def owner_net_argv(argv, *, env=(), writable=(), runtime=120, as_root=None) -> list[str]:
    """argv as the owner, for a read that needs the owner's own logins and the network, from a process
    that has neither (admission runs in the confined broker). As root it is a transient unit like
    github_argv's: no new privileges, no capabilities, home read-only except `writable`, no route to
    local networks. Unprivileged, it runs as is: it gains nothing the caller does not have."""
    base = ['GIT_TERMINAL_PROMPT=0', 'HOME=' + str(HOME), 'GH_CONFIG_DIR=' + str(HOME / '.config/gh'),
            'GH_PROMPT_DISABLED=1', 'GH_NO_UPDATE_NOTIFIER=1', 'PATH=/usr/local/bin:/usr/bin', 'LC_ALL=C', *env]
    as_root = _reader_root() if as_root is None else as_root
    if not as_root:
        return ['/usr/bin/env', '-i', *base, *argv]
    props = ['NoNewPrivileges=yes', 'ProtectSystem=strict', 'ProtectHome=read-only', 'PrivateTmp=yes',
             'PrivateDevices=yes', 'CapabilityBoundingSet=', 'RestrictSUIDSGID=yes', 'LockPersonality=yes',
             'WorkingDirectory=/', 'InaccessiblePaths=-/run/dbus -/run/user -/root -' + str(HOME / '.ssh'),
             'IPAddressAllow=127.0.0.53', 'IPAddressDeny=' + ' '.join(LOCAL_NETWORKS), 'RuntimeMaxSec=' + str(runtime),
             'MemoryMax=512M', *('ReadWritePaths=' + str(w) for w in writable)]
    return (['systemd-run', '--quiet', '--collect', '--wait', '--pipe', '--service-type=exec',
             '--expand-environment=no', '--uid=' + OWNER, '--gid=' + OWNER]
            + ['--property=' + p for p in props] + ['--setenv=' + e for e in base] + ['--', *argv])


#: Settings a worker could plant in the checkout's .git/config to divert the fetch or the owner's token:
#: each one set here, on the command line, which git reads after (and over) every config file.
FETCH_OVERRIDES = ('credential.helper=', 'credential.https://github.com.helper=',      # both resets first: git
                   'credential.helper=!/usr/bin/gh auth git-credential',                # applies helpers in order
                   'credential.useHttpPath=false',
                   'protocol.allow=never', 'protocol.https.allow=always', 'http.followRedirects=false',
                   'http.proxy=', 'https.proxy=', 'http.https://github.com.proxy=', 'http.sslVerify=true',
                   'http.https://github.com.sslVerify=true', 'http.sslCAInfo=/etc/ssl/certs/ca-certificates.crt',
                   'http.sslCAPath=', 'http.extraHeader=', 'http.cookieFile=',
                   'core.askPass=', 'core.hooksPath=/dev/null', 'core.fsmonitor=false', 'core.sshCommand=')


def fetch_argv(checkout, *, as_root=None) -> list[str]:
    """GitHub's main into the checkout's origin/main, nothing else, without the checkout's own git
    configuration ever taking part in the network fetch (a worker can write it, and URL-specific
    settings there would outrank any command-line override). The fetch runs in a fresh private bare
    repository whose object directory is the checkout's, so the objects land where the release reads
    them; then the checkout's origin/main moves, with hooks off. The upstream URL is named here, https
    only with certificate checks, no proxy or redirects, and the owner's gh login is the only
    credential. Only the checkout's .git is writable. What arrives is checked object by object against
    the commit GitHub names as main before anything uses it."""
    import shlex
    overrides = ' '.join('-c ' + shlex.quote(s) for s in FETCH_OVERRIDES)
    script = ('set -eu; checkout=$1; tmp=$(mktemp -d); trap \'rm -rf "$tmp"\' EXIT; '
              'git init --quiet --bare "$tmp/fetch.git"; '
              'have=$(git --git-dir="$checkout/.git" -c core.hooksPath=/dev/null rev-parse --verify --quiet '
              'refs/remotes/origin/main || true); '
              'export GIT_OBJECT_DIRECTORY="$checkout/.git/objects"; '
              'if [ -n "$have" ]; then git --git-dir="$tmp/fetch.git" update-ref refs/heads/have "$have"; fi; '
              'git --git-dir="$tmp/fetch.git" ' + overrides + ' fetch --quiet --no-tags --no-write-fetch-head '
              + shlex.quote(UPSTREAM) + ' ' + shlex.quote('+' + UPSTREAM_REF + ':refs/heads/main') + '; '
              'sha=$(git --git-dir="$tmp/fetch.git" rev-parse --verify refs/heads/main); '
              'unset GIT_OBJECT_DIRECTORY; '
              'git --git-dir="$checkout/.git" -c core.hooksPath=/dev/null update-ref refs/remotes/origin/main "$sha"')
    return owner_net_argv(['/bin/sh', '-c', script, 'om-fetch', str(checkout)],
                          env=('GIT_CONFIG_NOSYSTEM=1', 'GIT_CONFIG_GLOBAL=/dev/null'),
                          writable=(pathlib.Path(checkout) / '.git',), as_root=as_root)


def _ask_github(ref, run, as_root):
    as_root = _reader_root() if as_root is None else as_root
    try:
        p = (run or _run_bytes)(github_argv(as_root, ref), b'', 90)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ValueError('GitHub could not be asked (' + type(e).__name__ + ')')
    return p, [line for line in p.stdout.decode('ascii', 'replace').splitlines() if line.strip()]


def github_main(*, run=None, as_root=None) -> str:
    """GitHub's own answer for main (40 hex), or ValueError naming why there is none."""
    p, lines = _ask_github(UPSTREAM_REF, run, as_root)
    if p.returncode != 0 or len(lines) != 1:
        from om_redact import sanitize
        err = (p.stderr or b'').decode('utf-8', 'replace').strip().splitlines()
        said = sanitize(err[-1])[0][:160] if err else ''
        raise ValueError('GitHub gave no single answer for main (exit ' + str(p.returncode) + (': ' + said if said else '') + ')')
    sha, _, ref = lines[0].partition('\t')
    if ref.strip() != UPSTREAM_REF or not SHA1.fullmatch(sha):
        raise ValueError('GitHub\'s answer for main is malformed')
    return sha


def _owned(path: pathlib.Path, directory: bool) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return False
    kind = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    return kind and info.st_uid == PROTECTED_OWNER and not info.st_mode & 0o022


def _save(folder: pathlib.Path, record: dict) -> dict:
    atomic(folder / RECORD_NAME, json.dumps(record, indent=2, sort_keys=True) + '\n', 0o644)
    return record


def note(record: dict, **changes) -> dict:
    """Update a protected tree's record: the named reason a failure leaves behind."""
    record = dict(record, **changes, updated_at=iso_now().isoformat())
    return _save(pathlib.Path(record['path']).parent, record)


@contextmanager
def _copy_lock(folder, *, pruning=False):
    """Lock the directory inode across publication, exec and final readback."""
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, (fcntl.LOCK_EX if pruning else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        os.set_inheritable(fd, not pruning)
        yield
    finally:
        os.close(fd)


def prune(base: pathlib.Path, keep: int = KEEP_TREES, now_ns: int | None = None) -> list[str]:
    """Keep the newest trees, young trees and the newest copy of the installed release."""
    now_ns = time.time_ns() if now_ns is None else now_ns
    trees = sorted((p for p in base.iterdir() if TREE_NAME.fullmatch(p.name) and _owned(p, True)),
                   key=lambda p: int(TREE_NAME.fullmatch(p.name).group(2)), reverse=True)
    installed = installed_release()
    installed_copy = None
    if installed.get('state') == 'ok':
        for p in trees:
            tree = p / 'tree'
            if not _owned(tree, True):
                continue
            record = protected_identity(tree)
            if (record is not None and record['commit'] == installed.get('source_commit')
                    and record['source_tree'] == installed.get('source_tree')):
                installed_copy = p
                break
    removed = []
    for p in trees[keep:]:
        if p == installed_copy:
            continue
        if now_ns - int(TREE_NAME.fullmatch(p.name).group(2)) > PRUNE_AFTER_S * 10**9:
            with suppress(BlockingIOError, FileNotFoundError), _copy_lock(p, pruning=True):
                shutil.rmtree(p, ignore_errors=True)
                removed.append(p.name)
    return removed


def materialize_release(checkout, commit: str, origin: str, *, subject: str = '', run=None, as_root=None) -> dict:
    """A fresh protected copy of `commit` from the checkout's objects, and its record.

    Every object is re-hashed (om_protected_tree), so the copy is that commit's tracked files
    or nothing. A refusal keeps the folder and its record with the reason."""
    import om_protected_tree as pt
    if not SHA1.fullmatch(commit or ''):
        raise ValueError('A protected copy needs a full commit id; nothing was installed.')
    PROTECTED.mkdir(mode=0o755, exist_ok=True)
    if not _owned(PROTECTED, True):
        raise ValueError(str(PROTECTED) + ' is not a folder only root can write; nothing was installed.')
    prune(PROTECTED)
    folder = PROTECTED / (commit[:12] + '-' + str(time.time_ns()))
    os.mkdir(folder, 0o755)
    os.chmod(folder, 0o755)
    record = _save(folder, {'schema_version': 1, 'commit': commit, 'subject': subject, 'origin': origin,
                            'checkout': str(checkout), 'path': str(folder / 'tree'), 'source_tree': None,
                            'files': None, 'state': 'copying', 'reason': None, 'created_at': iso_now().isoformat()})
    try:
        done = pt.materialize(checkout, commit, folder / 'tree', run=run,
                              as_root=_reader_root() if as_root is None else as_root)
    except (pt.Unverified, OSError, ValueError, subprocess.TimeoutExpired) as e:
        note(record, state='refused', reason='copy: ' + str(e)[:300])
        raise ValueError('No protected copy of ' + commit[:12] + ' could be made (' + str(e)[:200]
                         + '); nothing was installed. Record: ' + str(folder / RECORD_NAME))
    os.chmod(folder / 'tree', 0o755)
    return note(record, state='copied', source_tree=done['tree'], files=done['files'])


def protected_identity(root) -> dict | None:
    """The record of a protected tree when `root` is one; None for a checkout or an archive copy.

    Only a tree inside PROTECTED, whose folders and record root alone can write, and whose
    record names exactly this path, counts: anything a worker could fake reads as None."""
    root = pathlib.Path(root)
    if root.name != 'tree':
        return None
    real = pathlib.Path(os.path.realpath(root))
    base = pathlib.Path(os.path.realpath(PROTECTED))
    if real.parent.parent != base or not TREE_NAME.fullmatch(real.parent.name):
        return None
    if not (_owned(base, True) and _owned(real.parent, True) and _owned(real, True)
            and _owned(real.parent / RECORD_NAME, False)):
        return None
    try:
        record = json.loads((real.parent / RECORD_NAME).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or os.path.realpath(str(record.get('path'))) != str(real) \
            or not SHA1.fullmatch(str(record.get('commit'))) or not SHA1.fullmatch(str(record.get('source_tree'))):
        return None
    return record


def verify_tree(root) -> tuple[bool, str]:
    """Verify Cut archives as data. For Git copies use tools/verify-release.py without git:
    it can only judge the folder against SHA256SUMS (archive mode), so every listed file
    must match and nothing else may be there. A stale manifest is never regenerated here;
    the commit must carry a valid one, as reviewed main does (CI runs the same check)."""
    root = pathlib.Path(root)
    from omctl.cli import detect_role
    from om_install import require_docker_free_kit
    import om_protected_tree as pt
    record = protected_identity(root)
    try:
        # Governed installs also come here, before executing their selected copy.
        require_docker_free_kit(root / 'kit', detect_role())
        if record and record.get('origin') == 'github-release':
            count, digest = pt.verify_manifest_tree(root)
            if digest != record.get('manifest_digest'):
                raise ValueError('Protected release manifest changed.')
            ok, text = True, f'PASS release manifest: {count} files verified.'
        else:
            p = subprocess.run([sys.executable, '-I', '-B', str(root / 'tools/verify-release.py')], capture_output=True,
                               text=True, timeout=300, cwd='/', env={'PATH': '/nonexistent', 'LC_ALL': 'C.UTF-8'})
            ok, text = p.returncode == 0, (p.stdout.strip() or p.stderr.strip() or 'no verdict')
    except (OSError, subprocess.TimeoutExpired) as e:
        ok, text = False, 'FAIL release manifest: the check could not run (' + type(e).__name__ + ')'
    except (pt.Unverified, ValueError) as e:
        ok, text = False, str(e)
    if record is not None:
        note(record, state='verified' if ok else 'failed', reason=None if ok else 'verify: ' + text[:300])
    return ok, text


def _release_read(argv, timeout, *, purpose):
    # The network reader returns bytes through stdout without a writable staging directory.
    command = owner_net_argv(argv, runtime=timeout, env=('XDG_CACHE_HOME=/tmp',) if _reader_root() else ())
    try:
        reply = _run_bytes(command, b'', timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f'{purpose} failed ({type(exc).__name__}). Nothing installed.') from None
    if reply.returncode:
        raise ValueError(f'{purpose} failed (exit {reply.returncode}). Nothing installed.')
    return reply.stdout


def _public_bytes(url, *, archive=False):
    import om_protected_tree as pt
    limit = pt.MAX_ARCHIVE if archive else 8 * 1024 * 1024
    return _release_read(['/usr/bin/curl', '--disable', '--fail', '--silent', '--location',
                          '--proto', '=https', '--max-filesize', str(limit), url],
                         180 if archive else 10, purpose='GitHub release download' if archive else 'GitHub release lookup')


def _release_api(path):
    return json.loads(_public_bytes(f'https://api.github.com/repos/{RELEASE_REPO}/{path}'))


def release_ref(name):
    ref = _release_api('git/ref/' + name)
    obj = ref.get('object') if isinstance(ref, dict) else None
    if (not isinstance(obj, dict) or ref.get('ref') != 'refs/' + name or obj.get('type') != 'commit'
            or not isinstance(obj.get('sha'), str) or not SHA1.fullmatch(obj['sha'])):
        raise ValueError('Expected a GitHub ref pointing to a commit: ' + name)
    return obj['sha']


def commit_on_main(commit: str, *, main: str | None = None) -> bool:
    """True only when `commit` is proven on GitHub's `main` (tip or ancestor). Fails closed on any ambiguity."""
    if not isinstance(commit, str) or not SHA1.fullmatch(commit):
        raise ValueError('Expected a full 40-hex commit SHA.')
    if main is None:
        main = release_ref('heads/main')
    elif not isinstance(main, str) or not SHA1.fullmatch(main):
        raise ValueError('Expected a full 40-hex main commit SHA.')
    if commit == main:
        return True
    data = _release_api(f'compare/{main}...{commit}?per_page=1')
    if not isinstance(data, dict):
        raise ValueError('GitHub compare returned a malformed answer.')
    status = data.get('status')
    ahead = data.get('ahead_by')
    behind = data.get('behind_by')
    base = data.get('base_commit')
    merge_base = data.get('merge_base_commit')
    if (status not in ('identical', 'behind', 'ahead', 'diverged')
            or type(ahead) is not int or ahead < 0
            or type(behind) is not int or behind < 0
            or not isinstance(base, dict) or base.get('sha') != main
            or not isinstance(merge_base, dict)
            or not isinstance(merge_base.get('sha'), str)
            or not SHA1.fullmatch(merge_base['sha'])):
        raise ValueError('GitHub compare returned an incomplete or unexpected answer.')
    if status == 'identical':
        return ahead == 0 and behind == 0 and merge_base['sha'] == commit
    if status == 'behind':
        return ahead == 0 and behind >= 1 and merge_base['sha'] == commit
    return False


def _release_tag(text):
    if not isinstance(text, str) or not RELEASE_TAG_RE.fullmatch(text):
        raise argparse.ArgumentTypeError('--tag must be a release tag like v0.6.630')
    return text


def release_catalog():
    """Return published versions, including pre-releases, in descending OS version order."""
    from om_core import os_version_key
    versions = []
    for page in range(1, 101):
        rows = _release_api(f'releases?per_page=100&page={page}')
        if not isinstance(rows, list):
            raise ValueError('GitHub release list unavailable.')
        for row in rows:
            if not isinstance(row, dict) or type(row.get('draft')) is not bool:
                raise ValueError('Malformed GitHub release.')
            if not row['draft'] and RELEASE_TAG_RE.fullmatch(str(row.get('tag_name'))):
                versions.append(row)
        if len(rows) < 100:
            return sorted(versions, key=lambda row: os_version_key(row['tag_name']), reverse=True)
    raise ValueError('Incomplete GitHub release list.')


def _release(tag, commit, sha256):
    if not (RELEASE_TAG_RE.fullmatch(tag) and SHA1.fullmatch(commit) and ASSET_DIGEST_RE.fullmatch('sha256:' + sha256)):
        raise ValueError('Invalid release record for ' + tag)
    return dict(tag=tag, version=tag[1:], commit=commit, archive_name=f'os-{tag[1:]}.tar.gz', archive_sha256=sha256)


def _select_github_release(tag=None, commit=None):
    if tag is None:
        releases = release_catalog()
        if not releases:
            raise ValueError('No published OS release found.')
        release = releases[0]
        tag = release['tag_name']
    else:
        if not RELEASE_TAG_RE.fullmatch(tag):
            raise ValueError('Invalid OS release tag.')
        release = _release_api('releases/tags/' + tag)
    if not isinstance(release, dict) or release.get('draft') is not False or release.get('tag_name') != tag:
        raise ValueError('Missing, draft or mismatched release for ' + tag)
    name = f'os-{tag[1:]}.tar.gz'
    assets = release.get('assets')
    if (not isinstance(assets, list) or len(assets) != 1 or not isinstance(assets[0], dict)
            or assets[0].get('name') != name or assets[0].get('state') != 'uploaded'):
        raise ValueError('Expected exactly one uploaded archive named ' + name)
    digest = assets[0].get('digest')
    if not isinstance(digest, str) or not ASSET_DIGEST_RE.fullmatch(digest):
        raise ValueError('Missing or invalid release SHA-256 for ' + name)
    return _release(tag, commit or release_ref('tags/' + tag), digest.removeprefix('sha256:'))


def release_tags(*, run=None, as_root=None) -> dict[str, str]:
    """Release tags on GitHub and their commits, newest first. Only a hint: a tag can be there before its release."""
    from om_core import os_version_key
    p, lines = _ask_github(RELEASE_TAGS, run, as_root)
    if p.returncode != 0 or not lines:
        raise ValueError('GitHub gave no release tags (exit ' + str(p.returncode) + ')')
    tags = {}
    for line in lines:
        row = TAG_ROW.match(line)
        if not row:
            raise ValueError("GitHub's answer for the release tags is malformed")
        if RELEASE_TAG_RE.fullmatch(row[2]):
            tags[row[2]] = row[1]      # the ^{} line of an annotated tag comes second and names its commit
    return dict(sorted(tags.items(), key=lambda item: os_version_key(item[0]), reverse=True))


#: Releases read in one look at most, and the longest wait after repeated errors.
LOOK_TAGS = 3
LOOK_WAIT_S = 3600
#: What the search remembers, in a file of its own. A file with anything else in it counts as damaged.
NOTE = dict(release=None, error=None, failures=0, failing_since=None, next_look=0, skip=0)


def read_release_note(path, now) -> dict:
    """The note of the last look. A damaged one is an empty note with an error, whatever is in it."""
    try:
        with open(path, 'rb') as file:
            data = file.read(8193)
        note = json.loads(data) if len(data) <= 8192 else {}
        release, error, failures, since, due, skip = (note[key] for key in NOTE)
        if (len(note) == len(NOTE) and type(failures) is type(skip) is int and 0 <= failures <= 1000 and 0 <= skip < 10000
                and all(type(value) in (int, float) and 0 <= value <= most
                        for value, most in ((due, now + LOOK_WAIT_S), (since if failures else 0, now)))
                and (len(error) <= 300 and error.isprintable() if failures else error is since is None)
                and (release is None or release == _release(*(release[key] for key in ('tag', 'commit', 'archive_sha256'))))):
            return note
    except FileNotFoundError:
        return dict(NOTE)
    except Exception:       # nothing in the file may stop the round
        pass
    return dict(NOTE, error='The note of the last look was damaged')


def find_release(note, now) -> dict:
    """One look for a finished release above the installed one. `note` is what read_release_note gave.

    What it offers is a hint: verified_release checks tag, archive and proof again before any use."""
    from om_core import os_version_key
    installed = installed_release()
    have = os_version_key(installed.get('version')) if installed.get('state') == 'ok' else ()
    kept, failures, skip = note['release'], note['failures'], note['skip']
    if not have or kept and os_version_key(kept['version']) <= have:
        kept = None
    if note['next_look'] > now:
        return dict(note, release=kept)
    error = None if failures else note['error']
    try:
        if not have:
            raise ValueError('Cannot identify the installed release')
        tags = release_tags()
        if kept and tags.get(kept['tag']) != kept['commit']:
            kept, error = None, error or kept['tag'] + ' was withdrawn or moved'
        above = [tag for tag in tags if os_version_key(tag) > have]
        # The newest tag is read in every look. Behind it the look goes on where the last one stopped.
        for tag in above[:1] + above[1 + skip:][:LOOK_TAGS - 1]:
            try:
                kept, skip = _select_github_release(tag, tags[tag]), 0
                break
            except (ValueError, RecursionError) as exc:
                error = error or f'{tag}: {exc}'
                kept = None if kept and kept['tag'] == tag else kept
        else:
            skip = skip + LOOK_TAGS - 1 if skip + LOOK_TAGS < len(above) else 0
    except Exception as exc:       # nothing may cost the wait
        error = str(exc) or type(exc).__name__
    if error is None:
        return dict(NOTE, release=kept, next_look=now)
    error = ''.join(char if char.isprintable() else ' ' for char in error[:300])
    return dict(release=kept, error=error, failures=min(failures + 1, 1000), failing_since=note['failing_since'] or now,
                next_look=now + (min(LOOK_WAIT_S, 300 * 2 ** min(failures, 10)) if failures else 0), skip=skip)


def _verify_provenance(archive, release):
    # gh enforces certificate claims, including the source commit, independently of the predicate.
    argv = ['/usr/bin/gh', 'attestation', 'verify', str(archive), '--hostname', 'github.com',
            '--repo', RELEASE_REPO, '--signer-workflow', RELEASE_WORKFLOW,
            '--source-ref', UPSTREAM_REF, '--source-digest', release['commit'],
            '--deny-self-hosted-runners', '--format', 'json']
    proofs = json.loads(_release_read(argv, 120, purpose='GitHub build attestation'))
    for proof in proofs if isinstance(proofs, list) else ():
        result = proof.get('verificationResult') if isinstance(proof, dict) else None
        statement = result.get('statement') if isinstance(result, dict) else None
        subjects = statement.get('subject') if isinstance(statement, dict) else None
        if isinstance(subjects, list) and any(
                isinstance(s, dict) and isinstance(s.get('digest'), dict)
                and s['digest'].get('sha256') == release['archive_sha256'] for s in subjects):
            return proof
    raise ValueError('GitHub build attestation does not cover this archive.')


def _archive_identity(tree):
    meta = tree / 'RELEASE.json'
    version = tree / 'VERSION'
    if meta.is_symlink() or version.is_symlink() or not meta.is_file() or not version.is_file():
        raise ValueError('Expected regular RELEASE.json and VERSION files.')
    data = json.loads(meta.read_bytes())
    required = {'schema_version', 'version', 'commit', 'tree'}
    extra = set(data) - required if isinstance(data, dict) else None
    if (not isinstance(data, dict) or not required <= set(data)
            or (extra and (extra != {'urgent'} or data['urgent'] is not True))
            or type(data['schema_version']) is not int or data['schema_version'] != 1
            or not isinstance(data['version'], str) or data['version'] != version.read_text().strip()
            or not data['version'] or not all(isinstance(data[k], str) and SHA1.fullmatch(data[k])
                                             for k in ('commit', 'tree'))):
        raise ValueError('Invalid Cut archive identity.')
    return data


def _checkout_commit(tree: pathlib.Path, record: dict | None = None) -> str | None:
    if isinstance(record, dict) and SHA1.fullmatch(str(record.get('commit') or '')):
        return record['commit']
    protected = protected_identity(tree)
    if isinstance(protected, dict) and SHA1.fullmatch(str(protected.get('commit') or '')):
        return protected['commit']
    if (tree / 'RELEASE.json').is_file() and not (tree / '.git').exists():
        try:
            commit = _archive_identity(tree).get('commit')
            if SHA1.fullmatch(str(commit or '')):
                return commit
        except (OSError, ValueError):
            return None
    if (tree / '.git').exists():
        import om_core as c
        try:
            done = subprocess.run(
                c.as_owner(['git', '-C', str(tree), 'rev-parse', 'HEAD']),
                capture_output=True, text=True, timeout=15,
            )
            head = done.stdout.strip() if done.returncode == 0 else ''
            if SHA1.fullmatch(head):
                return head
        except (OSError, ValueError, subprocess.SubprocessError):
            return None
    return None


def _check_checkout_downgrade(tree: pathlib.Path, role: str, requested_commit: str | None,
                              *, entry: pathlib.Path, record: dict | None = None) -> None:
    """Refuse an unnamed install from an older checkout; allow explicit --commit or transaction resume."""
    import om_release
    from om_core import os_version_key
    from omctl.style import echo
    installed = installed_release()
    if installed.get('state') == 'missing':
        return
    previous = om_release.Transaction.load()
    if previous is not None and previous.role == role and previous.status in ('failed', 'running'):
        return
    installed_ver = installed.get('version') if installed.get('state') == 'ok' else None
    if tree == om_release.KIT.parent:
        source_ver = om_release.checkout_version() or None
    else:
        try:
            source_ver = (tree / 'VERSION').read_text(encoding='utf-8').strip() or None
        except OSError:
            source_ver = None
    installed_key, source_key = os_version_key(installed_ver), os_version_key(source_ver)
    actual_commit = _checkout_commit(tree, record)
    cmd = f'sudo {entry} host update apply --no-pull --commit {actual_commit or "FULL_COMMIT"}'
    if installed_key and source_key:
        if source_key >= installed_key:
            return
        if requested_commit is not None:
            if actual_commit and requested_commit == actual_commit:
                echo(f'Going back from {installed_ver} to older release {source_ver} ({actual_commit[:12]}) as requested.')
                return
            if actual_commit:
                raise ValueError(
                    f'This checkout is at {actual_commit}, not --commit {requested_commit}; '
                    f'refusing to install older release {source_ver} over installed {installed_ver}.'
                )
            raise ValueError(
                f'Cannot verify this checkout\'s commit against --commit {requested_commit}; '
                f'refusing to install older release {source_ver} over installed {installed_ver}.'
            )
        raise ValueError(
            f'Refusing to install older release {source_ver} over installed {installed_ver}. '
            f'To go back to this checkout explicitly, run: {cmd}'
        )
    if requested_commit is not None:
        if actual_commit and requested_commit == actual_commit:
            echo(
                f'Cannot compare version numbers (installed {installed_ver or installed.get("state")}, '
                f'source {source_ver or "unknown"}); continuing to {actual_commit[:12]} as requested.'
            )
            return
        raise ValueError(
            f'Cannot compare version numbers (installed {installed_ver or installed.get("state")}, '
            f'source {source_ver or "unknown"}), and --commit {requested_commit} does not match '
            f'this checkout ({actual_commit or "unknown"}).'
        )
    raise ValueError(
        f'Cannot compare installed version ({installed_ver or installed.get("state")}) with source version '
        f'({source_ver or "unknown"}); refusing to guess. To install this checkout explicitly, run: {cmd}'
    )


def _require_protected_cut(tree, record):
    # Identity comes from the protected record read before verify_tree updates its status.
    try:
        meta = _archive_identity(tree)
        if (record is not None and record.get('path') == str(tree) and record.get('schema_version') == 1
                and record['commit'] == meta['commit'] and record['source_tree'] == meta['tree']):
            return
    except (OSError, ValueError):
        pass
    raise ValueError('The Cut archive needs a matching root-owned source.json and VERSION before installation.')


def release_matches(record, installed):
    """Match the protected archive against the installed release.json."""
    return (installed.get('state') == 'ok' and record['version'] == installed.get('version')
            and record['commit'] == installed.get('source_commit')
            and record['source_tree'] == installed.get('source_tree')
            and record['manifest_digest'] == installed.get('manifest_digest'))


def require_release_base(record):
    """Under the transaction lock, before any lifecycle or maintenance effects."""
    if record and record.get('origin') == 'github-release' and record.get('base') != installed_release():
        raise ValueError('The installed release changed during preparation. Plan again.')


def _require_compatible_installer(tree):
    """Read the verified target as data. Only the installed code supplies the expected layout."""
    from om_release import INSTALL_LAYOUT
    child = tree / 'kit/lib/om_release.py'
    lines = child.read_bytes().splitlines() if child.is_file() else []
    # Unmarked releases predate the move and cannot be installed in this layout.
    layouts = [line for line in lines if line.lstrip().startswith(b'INSTALL_LAYOUT')]
    if layouts != [f"INSTALL_LAYOUT = '{INSTALL_LAYOUT}'".encode()]:
        raise ValueError("Incompatible OS layout. Follow the manual migration in MAINTAIN.md "
                         "and run move-layout.py from a verified release. "
                         "Run no other update meanwhile.")
    if b'LOCKED_RELEASE_BASE = True' not in lines:
        raise ValueError('Use the verified manual procedure in MAINTAIN.md. Run no other update meanwhile.')


@contextmanager
def verified_release(tag=None, *, commit=None, expected=None, persist=False, admission=False, check_only=False):
    """Only an installation keeps a protected copy. Every attempt gets fresh verified bytes."""
    import om_protected_tree as pt
    from om_core import os_version_key
    installed = dict(installed_release())
    automatic = persist or admission or not check_only
    if automatic and (installed.get('state') != 'ok' or not os_version_key(installed.get('version'))):
        raise ValueError('Cannot identify the installed release. Check the installed release record.')
    release = _select_github_release(tag)
    if commit is not None and release['commit'] != commit:
        raise ValueError('Release tag does not match the requested commit. Nothing installed.')
    if expected is not None and release != expected:
        raise ValueError('Release changed after planning. Nothing installed.')
    if tag is None and installed['state'] == 'ok':
        key = os_version_key(installed['version'])
        if not key or os_version_key(release['version']) < key:
            raise ValueError('Refusing a possible downgrade. Name the older release explicitly with --tag.')
    # The verifier has a private /tmp. Admission can write only inside admin (0711). The verifier traverses it by name.
    parent = (VAR / 'admin' if admission else VAR) if _reader_root() else None
    with tempfile.TemporaryDirectory(prefix='.os-release-', dir=parent) as tmp:
        folder = pathlib.Path(tmp)
        archive = folder / release['archive_name']
        url = f"{UPSTREAM}/releases/download/{release['tag']}/{archive.name}"
        data = _public_bytes(url, archive=True)
        if hashlib.sha256(data).hexdigest() != release['archive_sha256']:
            raise ValueError('Release archive SHA-256 mismatch. Nothing unpacked or installed.')
        archive.write_bytes(data)
        if _reader_root():
            archive.chmod(0o644)
            folder.chmod(0o711)
        proof = _verify_provenance(archive, release)
        if archive.read_bytes() != data:
            raise ValueError('Archive changed during verification.')
        tree = folder / 'tree'
        try:
            # Use the exact bytes we hashed, even if the temporary name changes afterward.
            pt.unpack_archive(io.BytesIO(data), tree, 'os-' + release['version'])
            count, digest = pt.verify_manifest_tree(tree)
        except pt.Unverified as exc:
            raise ValueError('Invalid release archive: ' + str(exc)) from None

        identity = _archive_identity(tree)
        if identity['version'] != release['version'] or identity['commit'] != release['commit']:
            raise ValueError('Archive version or commit differs from the attested tag.')
        if _select_github_release(release['tag']) != release:
            raise ValueError('Release tag or asset changed during verification.')
        record = dict(release, schema_version=1, origin='github-release', source_tree=identity['tree'],
                      path=str(tree), files=count, manifest_digest=digest, attestation=proof,
                      state='verified', reason=None, created_at=iso_now().isoformat(), base=installed)
        if automatic:
            _require_compatible_installer(tree)
        if not persist:
            yield record
            return
        if not _reader_root():
            raise ValueError('Only root may save a protected release.')
        from om_install import require_docker_free_kit
        require_docker_free_kit(tree / 'kit', 'dev', required=True)
        PROTECTED.mkdir(mode=0o755, exist_ok=True)
        if not _owned(PROTECTED, True):
            raise ValueError('Unsafe protected release folder.')
        prune(PROTECTED)
        target = PROTECTED / (release['commit'][:12] + '-' + str(time.time_ns()))
        record['path'] = str(target / 'tree')
        _save(folder, record)
        tree.chmod(0o755)
        folder.chmod(0o755)
        with _copy_lock(folder):
            folder.rename(target)
            yield record


def release_summary(head, checkout=None) -> list[str]:
    """What the owner is about to install, from verified objects and root-owned code: the version over
    the installed release, and the paths it changes. Lines for the terminal; never the reason to
    install, only what to check."""
    try:
        import om_admin_fam_dev as dev
        plan = dev.release_plan_of(checkout or source_root(), head)
    except Exception as e:
        return ['  Summary              unavailable (' + type(e).__name__ + ': ' + str(e)[:160] + ')']
    installed = plan.get('installed') or {}
    paths = [p['path'] for p in plan['paths']]
    lines = ['  Version              ' + str(plan['version']) + ' over ' + str(installed.get('version') or '?') + ' ('
             + str(installed.get('commit') or '?')[:12] + ')']
    if plan.get('diff_error'):
        lines.append('  Changes              unreadable (' + str(plan['diff_error'])[:160] + ')')
    else:
        lines.append('  Changes              ' + str(len(paths)) + ' paths' + (': ' + ', '.join(paths[:6])
                                                                             + (' …' if len(paths) > 6 else '') if paths else ''))
    return lines


def protect_checkout(checkout: pathlib.Path, *, run=None, as_root=None, lookup=None, named=None) -> dict:
    """The commit root installs on dev, copied and protected (#62 F-1).

    The checkout's HEAD says which commit is meant, and GitHub's answer for main is shown beside it.
    Neither proves review: coding workers move refs and, with the owner's GitHub login, can push to
    main (#62 review B-2). So root installs only the commit the owner names in full: on the command
    line (--commit) or typed at the terminal after the
    summary. Nothing pre-answers it, and a 12-digit prefix is not enough (#62 review M-1)."""
    import om_protected_tree as pt
    from omctl.style import echo
    try:
        head, data = read_commit(checkout, 'HEAD', run=run, as_root=as_root)
    except (pt.Unverified, OSError, subprocess.TimeoutExpired) as e:
        raise ValueError('Cannot read the commit of the checkout at ' + str(checkout) + ' (' + str(e)[:160]
                         + '); nothing was installed.')
    subject = commit_subject(data)
    try:
        main, why = (lookup or github_main)(), None
    except ValueError as e:
        main, why = None, str(e)
    echo('\nRelease source         ' + head + '\n                       "' + subject + '"')
    echo('  GitHub main          ' + ('this commit' if main == head else main if main else 'unknown: ' + str(why)[:120]))
    for line in release_summary(head, checkout):
        echo(line)
    if named is not None:
        if named != head:
            raise ValueError('The checkout is at ' + head + ', not the commit you named (' + named + '); nothing was '
                             'installed.')
        origin = 'owner-named'
    else:
        from om_manage import confirm
        echo('Root installs only a commit you name in full: coding workers can move the checkout\'s refs and push '
             'to GitHub\'s main with your login.')
        try:
            confirm('Install ' + head[:12] + '… as root? Type the full commit id you reviewed (or rerun with --commit).',
                    head)
        except ValueError as e:
            raise ValueError(str(e) + ' Nothing was installed.') from None
        origin = 'owner-confirmed'
    record = materialize_release(checkout, head, origin, subject=subject, run=run, as_root=as_root)
    echo('Release source: ' + head[:12] + ' "' + subject + '" (named by you), protected copy ' + record['path'])
    return record


def handover_root(checkout: pathlib.Path, role: str, named: str | None = None) -> pathlib.Path:
    """The tree the installed kit hands `update plan|apply` to.

    Unprivileged callers use the checkout itself.
    Root on dev hands over to a protected copy of the
    checkout's commit instead: coding workers can write the checkout's files, refs and git
    configuration, so root never runs or installs its working tree. The child finds its
    source through OM_KIT_SOURCE, as source_root() always has."""
    if role != 'dev':
        raise ValueError('Unsupported update role.')
    if os.geteuid() != 0:
        return checkout
    record = protect_checkout(checkout, named=named)
    os.environ['OM_KIT_SOURCE'] = record['path']
    os.environ['PYTHONDONTWRITEBYTECODE'] = '1'      # the copy stays exactly the commit's files
    return pathlib.Path(record['path'])


def _install_noted(source: pathlib.Path, install) -> int:
    """Run the install; a protected source's record says how it ended."""
    record = protected_identity(source)
    try:
        code = install()
    except BaseException as e:
        if record is not None:
            from om_redact import sanitize
            note(record, state='failed', reason='install: ' + sanitize(type(e).__name__ + ': ' + str(e))[0][:300])
        raise
    if record is not None:
        note(record, state='installed' if code == 0 else 'installed-with-warnings')
    return code


# ---------- update ----------

def host_update_accept(spec, rest, inv) -> int:
    """Installed dev acceptance: no checkout handover or installer execution."""
    ap = argparse.ArgumentParser(prog='omctl ' + spec.name)
    ap.add_argument('action', nargs='?', choices=('plan', 'apply'), default='plan')
    ap.add_argument('--json', action='store_true')
    args = ap.parse_args(rest)
    from omctl.model import Refused
    if spec.path[-1] == 'plan' and args.action != 'plan':
        raise Refused('accept plan is read-only; use host update accept apply.')
    if args.action == 'apply' and os.geteuid() != 0:
        raise Refused('Run host update accept apply with sudo.')
    if args.action == 'apply':
        import om_hold
        om_hold.assert_no_hold('host.update.accept')
    import om_release_lane
    result = om_release_lane.accept(args.action, json_output=args.json)
    if args.json:
        print(json.dumps(result, sort_keys=True))
    else:
        print(result['status'] + (' ' + result['code'] if result['code'] else ''))
        if result['recovery']:
            print('Next recovery step: ' + result['recovery'])
        if result.get('recovery_command'):
            print('Recovery command: ' + result['recovery_command'])
    return 0 if result['status'] == 'COMPLETE' or (args.action == 'plan' and not result['code']) else 1


def update_parser() -> argparse.ArgumentParser:
    """The options `update plan|apply` accepts.

    Built here rather than inside `update_main` so that `relaunch_argv` can be
    held to it: a re-exec that quietly dropped a flag would install something
    other than what was asked for, and nothing at runtime would say so.
    """
    ap = argparse.ArgumentParser(prog='omctl host update')
    # The same words the registry uses. A second vocabulary for the action is what
    # let the handover forward a command line the entry point could not parse.
    ap.add_argument('action', choices=['plan', 'apply'])
    # The release is the default; each maintenance part is a separate decision.
    ap.add_argument('--system', action='store_true')
    ap.add_argument('--orca', action='store_true')
    ap.add_argument('--all', action='store_true')
    ap.add_argument('--missing', action='store_true')
    ap.add_argument('--yes', action='store_true')
    ap.add_argument('--activate', action='store_true')
    ap.add_argument('--detach', action='store_true')
    ap.add_argument('--resume-job', metavar='JOB')
    ap.add_argument('--json', action='store_true')
    # Only these developer tools, at their newest, with this release's installers: no release, no Arch transaction.
    ap.add_argument('--only', type=_only)
    # The commit root installs on dev, named in full (#62 F-1); the terminal asks for it otherwise.
    ap.add_argument('--commit', type=_full_commit)
    ap.add_argument('--tag', type=_release_tag)
    ap.add_argument('--check-only', action='store_true')
    pull = ap.add_mutually_exclusive_group()
    pull.add_argument('--pull', action='store_true')
    pull.add_argument('--no-pull', action='store_true')
    return ap


def _only(text):
    from om_machine_update import only_tools
    try:
        return only_tools(text)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from None


def _full_commit(text):
    if not SHA1.fullmatch(text or ''):
        raise argparse.ArgumentTypeError('--commit takes the full 40-hex commit id')
    return text


def scope_of(a) -> frozenset:
    """The maintenance parts a parsed command line selects, as one frozen set.

    `--all` and `--system --orca` are the same selection; the empty set is the release
    alone. Computed once, then carried unchanged to the machine update and its record.
    """
    from om_machine_update import ALL, ORCA, SYSTEM
    if a.all:
        return ALL
    return frozenset(part for part, chosen in ((SYSTEM, a.system), (ORCA, a.orca)) if chosen)


def relaunch_argv(a, no_pull: bool = False) -> list:
    """This same run, spelled as a command line for `kit/bin/omctl`.

    Both re-execs below replace this process with the omctl entry point, and
    that program parses what it is handed against the command registry, not
    against the parser in `update_main`. The two vocabularies are not the same
    words: there, `update` is a group and the action is its subcommand `apply`.
    So the line is rebuilt from the parsed options rather than forwarded, and it
    is rebuilt from the namespace rather than from the raw argv, because argparse
    accepts the flags in any order and a restart must not depend on which one the
    owner happened to type first.

    Forwarding this parser's own argv would hand the entry point `update` alone,
    a group with no subcommand, and the child would stop with `Incomplete command:
    update` having installed nothing.

    `no_pull` is the restart after a fast-forward. It also drops `--pull`, which
    has already been answered and which argparse refuses next to `--no-pull`.
    """
    argv = ['host', 'update', a.action]
    # Spelled from the selection, so a restart asks for the same parts whatever the
    # spelling: --system --orca comes back as --all, which means the same thing.
    from om_machine_update import scope_name
    selected = scope_name(scope_of(a))
    if selected:
        argv.append('--' + selected)
    if a.missing:
        argv.append('--missing')
    if a.only:
        argv += ['--only', ','.join(sorted(a.only))]
    if a.yes:
        argv.append('--yes')
    if a.activate:
        argv.append('--activate')
    if a.json:
        argv.append('--json')
    if no_pull or a.no_pull:
        argv.append('--no-pull')
    elif a.pull:
        argv.append('--pull')
    if a.check_only:
        argv.append('--check-only')
    if a.tag:
        argv += ['--tag', a.tag]
    if a.commit:
        # The handover answers it; a child that hands over again is told the same commit.
        argv += ['--commit', a.commit]
    return argv


def reexec_to_checkout(argv, entry: pathlib.Path) -> None:
    """Hand over to the reviewed checkout's own updater.

    The installed tree refuses to install over itself, so this verifies the
    checkout and then replaces this process with it. `entry` is the checkout
    executable to run; it is passed in rather than assumed, because which file
    that is changes between releases and the *installed* copy of this function is
    what performs the handover.

    The argv is checked against the registry for the same reason: an installed
    kit hands a command line to a *newer* checkout, so this is the one place that
    can notice the surface has moved under it. A named refusal here beats a
    usage error from the child that names neither the update nor this handover.
    """
    if not entry.is_file():
        raise ValueError('No reviewed source checkout at ' + str(entry.parents[2])
                         + '. Clone it or set OM_KIT_SOURCE.')
    from omctl import cli
    from omctl.model import Usage
    role = cli.detect_role()
    try:
        spec, _ = cli.resolve(argv, role)
        valid = spec.path[:2] == ('host', 'update')
    except Usage:
        valid = False
    if not valid:
        raise ValueError('Refusing to hand over a command line ' + str(entry)
                         + ' cannot run: ' + ' '.join(argv) + '. The entry point takes the'
                         ' omctl surface, so this kit is too old to update from.')
    from om_install import require_docker_free_kit, verified_source
    require_docker_free_kit(entry.parents[1], role)
    if not verified_source(entry.parents[2], 'before the handover'):
        raise ValueError('Source checkout failed release verification; nothing installed.')
    from omctl.cli import replace_process
    replace_process(entry, list(argv))


def prepare_checkout(root: pathlib.Path, a) -> bool:
    """Refuse unreviewed changes, then decide the pull. True when the checkout moved.

    A checkout with changes outside its commit is never pulled, verified or installed:
    fast-forwarding past it is refused by Git's rules, and installing it would certify
    what nobody reviewed. It is left exactly as it is. Diverged, ahead and fetch failures
    are pull_checkout's own refusals, which keep the checkout as it stands.

    Under root on dev this refusal is a courtesy, not the boundary: `git status` there
    reads configuration a coding worker can write, and a planted fsmonitor can make it
    say the tree is clean. What keeps unreviewed bytes from being installed is that root
    installs only a protected copy of one commit (handover_root).
    """
    from om_install import pull_checkout, unreviewed_changes
    from omctl.model import Refused
    changes = unreviewed_changes(root)
    if changes:
        shown = '\n'.join('  ' + line for line in changes[:5])
        more = '\n  … and ' + str(len(changes) - 5) + ' more' if len(changes) > 5 else ''
        raise Refused('The checkout at ' + str(root) + ' holds changes that are not in a reviewed commit:\n'
                      + shown + more + '\nNothing was pulled, verified or installed, and nothing in the '
                      'checkout was changed. Commit, stash or remove them (git status), then rerun.')
    return False if a.no_pull else pull_checkout(root, assume_yes=a.pull)


def update_main(argv=None, here: pathlib.Path | None = None) -> int:
    """`omctl host update plan|apply`.

    `here` is the directory of the running entry point, which decides whether this
    is the installed tree handing over to a checkout, or the checkout doing the work.
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    a = update_parser().parse_args(argv)
    from omctl.cli import detect_role
    from omctl.model import Refused
    role = detect_role()
    from om_machine_update import ORCA
    scope = scope_of(a)
    root = here or INSTALLED
    if a.check_only:
        if (a.action != 'apply' or role != 'dev' or scope or a.only or a.missing or a.activate or a.detach
                or a.resume_job or a.yes or a.json or a.pull or a.no_pull or a.commit):
            raise Refused('Use host update apply --check-only with only an optional --tag v0.6.N.')
        with verified_release(a.tag, check_only=True) as record:
            print(f"Verified {record['tag']} from {record['commit']} with GitHub build attestation.")
            print(f"Source tree {record['source_tree']}")
            print(f"Archive SHA-256 {record['archive_sha256']}   Manifest SHA-256 {record['manifest_digest']}")
        print('No copy was kept. Nothing was installed.')
        return 0
    if a.tag and (a.action != 'apply' or root != INSTALLED or not a.commit or a.only or a.detach or a.pull):
        raise Refused('Use --tag with --commit FULL_COMMIT on the installed updater, without --only, --detach or --pull.')
    if a.resume_job and not a.detach:
        raise Refused('--resume-job requires --detach and the commit of the recorded install job.')
    if a.detach:
        if (a.action != 'apply' or role != 'dev' or root != INSTALLED or os.geteuid() != 0
                or scope or a.missing or a.only or a.activate or a.json
                or not (a.no_pull and a.commit and a.yes)):
            raise Refused('Use the installed sudo omctl host update apply --no-pull --commit COMMIT --yes --detach.')
        from om_release_jobs import start, sudo_lead_run
        job = start('install', a.commit, sudo_lead_run(), retry=a.resume_job)
        print(json.dumps(job, indent=2))
        return 0 if job['ok'] else 1
    if a.activate and ORCA not in scope:
        raise Refused('--activate only pre-answers the DRAINED that the Orca part needs. A release apply '
                      'and --system never restart Orca; add --orca or --all, or activate staged policy '
                      'later with sudo omctl host orca activate apply.')
    if role != 'dev':
        raise Refused('Only the development host can run an update.')
    if a.json and a.action == 'apply':
        raise Refused('--json is supported for update plan and update status, not for apply.')
    if a.pull and a.action == 'plan':
        raise Refused('--pull applies only to update apply; update plan never pulls.')
    if a.only and (a.orca or a.all or a.missing or a.activate):
        raise Refused('--only updates the named developer tools alone; it takes no --orca, --all, --missing or '
                      '--activate.')
    if a.missing and (a.system or a.all):
        raise Refused('--system already installs every declared package, with the full Arch upgrade; use --missing '
                      'alone to install only what is absent without upgrading anything.')
    if a.action == 'apply' and role == 'dev':
        import om_hold
        om_hold.assert_no_hold('host.update.apply')

    if a.only:
        # Named tools only, with the installed release's own installers (or Hermes's protected copy of that
        # commit): no checkout code runs as root, so there is no commit to name and no release part (4.1.9).
        if a.commit:
            raise Refused('--only runs the installed release\'s own installers; it takes no --commit.')
        if root != INSTALLED:
            record = protected_identity(root.parent)
            copy, installed = (record or {}).get('commit'), installed_release().get('source_commit')
            if not (copy and installed and copy == installed):
                raise Refused('--only runs only from the installed release. Install this release first '
                              '(sudo omctl host update apply), then run --only.')
        import om_machine_update
        if a.only == {'junie'}:
            return om_machine_update.skip_junie(as_json=a.json)
        if 'junie' in a.only:
            from contextlib import redirect_stdout
            with redirect_stdout(sys.stderr):
                om_machine_update.skip_junie()
            a.only = a.only - {'junie'}

    if a.yes or a.activate:
        from om_manage import authorize
        if a.yes:
            authorize('INSTALL', 'INSTALL-PACKAGES', 'PACKAGES')
        # Named separately because it destroys work in progress, unlike the others.
        if a.activate:
            authorize('DRAINED')

    if a.only:
        if a.action == 'plan':
            if a.json:
                resolved = om_machine_update.plan(root, role, strict=False, scope=frozenset({'system'}), only=a.only)
                # Every tool the run moves is named here as in the text plan: the named ones (`relinked` when one
                # already at its newest still moves into CE's lock), each tool nobody named that moves into CE's
                # lock at its running version, and an incomplete tree's rebuild.
                agy_reinstall = om_machine_update.agy_reinstall(resolved)
                print(json.dumps({'only': sorted(a.only), 'blocked': resolved.get('blocked') or {}, 'changes': [
                    {'tool': t, 'installed': was, 'newest': to} for t, was, to in om_machine_update.only_changes(root, resolved)],
                    'relocked': resolved.get('relocked') or {}, 'relinked': resolved.get('relinked') or [],
                    'repair': resolved.get('repair'),
                    **({'agy_reinstall': agy_reinstall} if agy_reinstall else {})}))
                return 1 if resolved.get('blocked') else 0
            text = om_machine_update.render_only_plan(root, role, a.only)
            print(text)
            return 1 if text.startswith('Cannot look up') else 0
        from om_core import DEV_HOST, require_host
        require_host(DEV_HOST)
        if root != INSTALLED and record.get('origin') == 'github-release':
            import om_release
            with om_release.transaction_lock(role):
                require_release_base(record)
                return om_machine_update.apply_tools(root, role, a.only)
        return om_machine_update.apply_tools(root, role, a.only)
    if root == INSTALLED and (a.tag or release_host()):
        if a.pull:
            raise Refused('Installed OS updates use GitHub releases. Omit --pull.')
        if a.action == 'apply' and not _reader_root():
            raise Refused('Run the installed release update with sudo.')
        with verified_release(a.tag, commit=a.commit, persist=a.action == 'apply') as record:
            tree = pathlib.Path(record['path'])
            if _reader_root() and (not a.commit or a.tag):
                from om_manage import confirm
                confirm(f"Run verified {record['tag']} at {record['commit']} as root? Type the full reviewed commit.",
                        record['commit'])
            a.commit, a.tag = record['commit'], None
            child = relaunch_argv(a, no_pull=True)
            if a.action == 'plan':
                return subprocess.run([sys.executable, '-I', '-B', str(tree / 'kit/bin/omctl'), *child],
                                      env=dict(os.environ, OM_KIT_SOURCE=str(tree))).returncode
            os.environ.update(OM_KIT_SOURCE=str(tree), PYTHONDONTWRITEBYTECODE='1')
            return reexec_to_checkout(child, tree / 'kit/bin/omctl')
    if root == INSTALLED:
        checkout = source_root()
        if a.action == 'apply':
            # The pull is decided here, by the root-owned installed copy, before anything
            # from the checkout runs as root: a checkout holding unreviewed changes is
            # refused, a clean one that is behind is fast-forwarded on PULL, and only the
            # tree that results is verified and exec'd. The child is told --no-pull, so it
            # never fetches or asks a second time. Root on dev execs a protected copy of the
            # resulting commit, never the checkout (handover_root).
            prepare_checkout(checkout, a)
            reexec_to_checkout(relaunch_argv(a, no_pull=True), handover_root(checkout, role, a.commit) / 'kit/bin/omctl')
        else:
            reexec_to_checkout(relaunch_argv(a), handover_root(checkout, role, a.commit) / 'kit/bin/omctl')

    from om_install import require_docker_free_kit, verified_source
    import om_release
    if a.action == 'apply' and not a.no_pull:
        # Only a run that did not come through the installed tree decides the pull here:
        # the recovery path that runs the checkout directly. Pulling changes what is about to be installed, so
        # on success this re-execs, and verifies first: the new code must not run as root
        # before its own bytes have been checked.
        if prepare_checkout(root.parent, a):
            require_docker_free_kit(root, role, required=True)
            if not verified_source(root.parent, 'after the fast-forward'):
                raise ValueError('Source checkout failed release verification after the fast-forward; nothing installed.')
            from omctl.cli import replace_process
            replace_process(root / 'bin/omctl', relaunch_argv(a, no_pull=True))
    if a.action == 'apply':
        if role == 'dev':
            import om_hold
            om_hold.assert_no_hold('host.update.apply')
        # Verification belongs to the bytes about to be copied into /usr/local, and
        # the handover's check is not that: a fast-forward replaces the verified
        # source afterwards, and a checkout invocation never passed through the
        # handover at all. Cheap enough to repeat, and the only run that certifies
        # what is installed is this one.
        metadata = root.parent / 'RELEASE.json'
        direct_cut = a.no_pull and root != INSTALLED and (metadata.exists() or metadata.is_symlink())
        record = protected_identity(root.parent) if direct_cut else None
        if not verified_source(root.parent, 'the source being installed'):
            raise ValueError('Source checkout failed release verification; nothing installed.')
        if direct_cut:
            _require_protected_cut(root.parent, record)
        _check_checkout_downgrade(root.parent, role, a.commit, entry=root / 'bin/omctl', record=record)
    if a.action == 'plan':
        p = om_release.plan(role, scope=scope)
        if a.json:
            from omctl import model
            print(model.dumps(model.envelope(model.Result(status=model.OK, data=p.as_dict()), 'update plan')))
        else:
            from omctl import style
            print(om_release.render_plan(p, style=style.stdout()))
        return 0
    from om_manage import DetachedConfirmationRequired
    from om_release_jobs import InstallLockBusy, clean_install_base, install_lock, queue_install_relaunch
    release_lock = None
    prior = job_id = None
    if role == 'dev' and os.geteuid() == 0 and os.environ.get('OM_DETACHED_RELEASE') == '1':
        expected_base = os.environ.get('OM_RELEASE_RETRY_BASE')
        release_lock = install_lock(expected_base)
        job_id = os.environ.get('OM_RELEASE_JOB_ID')
        if job_id and a.commit:
            prior = expected_base if expected_base is not None else clean_install_base(a.commit)
    try:
        with release_lock if release_lock is not None else nullcontext():
            return _install_noted(root.parent, lambda: om_release.apply(
                role, scope=scope, activate=a.activate, missing=a.missing))
    except InstallLockBusy as error:
        print(f'error: {error}', file=sys.stderr, flush=True)
        try:
            if queue_install_relaunch(a.commit, job_id, prior):
                print(f'Retry when clear: sudo omctl host update apply --no-pull --commit {a.commit} --yes --detach', flush=True)
        except (OSError, ValueError, subprocess.SubprocessError) as failure:
            print(f'Could not queue the install retry: {failure}', file=sys.stderr, flush=True)
        return error.exit_code
    except DetachedConfirmationRequired as error:
        print(error, file=sys.stderr)
        return error.exit_code
