"""`omctl host hermes preserve|restore`: publish and recover OM Hermes personal state.

Four age-encrypted parts hold everything and go to Git LFS, to the private state repository's main;
nothing of them is readable there, and no name of a file leaves them (os#263). Manual only:
nothing schedules it, and ordinary Hermes updates never need it.

Split of work: the snapshot is built as om-hermes in a PrivateNetwork unit (SQLite backup,
tar, zstd, age to the public recipient); root only commits, pushes and reads back, in a
root-only checkout, with a repository-scoped deploy key, hooks off, a fixed LFS endpoint
and GitHub's pinned host key. An incomplete capture never advances main, and an uncertain
push is never reported as published.
"""
from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import inspect
import json
import os
import pathlib
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid

import om_hermes_paths as hp
from om_core import (DEV_HOST, INSTALLED, atomic, iso_now, local_time, preserve_destroy_transport,
                     preserve_read_transport, preserve_root_dir, preserve_state_settings, read_regular_file, run)
from omctl.style import echo

REPO_DIR = hp.PRESERVE / 'repo'
STAGING = hp.PRESERVE / 'staging'
KNOWN_HOSTS = hp.PRESERVE / 'known_hosts'
READABLE_BRANCH = hp.READABLE_BRANCH
READABLE_COMMIT_MARKER = 'Reading copy only; restore never uses this branch.'
MEMORY_SCRATCH_ROOT = pathlib.Path('/run/om-hermes-preserve-mem')
LFS_PATTERN = 'payload/*.age filter=lfs diff=lfs merge=lfs -text\n'
POINTER = re.compile(r'version https://git-lfs\.github\.com/spec/v1\noid sha256:([0-9a-f]{64})\nsize (\d+)\n?\Z')
README_TEXT = f"""# OM Hermes state backup

This private repository holds manually preserved OM Hermes personal state from {DEV_HOST}, written by
`sudo omctl host hermes preserve apply`.

- `payload/`: four age-encrypted parts stored in Git LFS (`databases`, `personal`, `sessions`, `supporting`).
  The private recovery identity stays off {DEV_HOST} with the owner; this repository never holds it.
- `manifest.json`: each part's digest, size and file count, and the recovery recipient fingerprint.
  No file names from Hermes appear here.
- `RESTORE.md`: step-by-step restore instructions (see also `docs/agents/HERMES.md` in the OS repository).

Credentials, logins and the Telegram bot token are never backed up.
To prove the newest backup from a workstation without restoring anything, run `Export-HermesRestore.ps1 -ReadBack`.
"""
RESTORE_TEXT = f"""# Restoring OM Hermes

This repository holds manually preserved OM Hermes state from {DEV_HOST}, written only by
`omctl host hermes preserve apply`.

- `payload/`: four age-encrypted parts (Git LFS): databases, sessions, personal, supporting. The private
  identity is kept off the machine by the owner; the repository never holds it.
- `manifest.json`: each part's digest, size and number of files, and the recovery recipient fingerprint. It
  names no file: every name is inside the encrypted parts.

Restore: the private identity never goes to {DEV_HOST}. Decrypt on the owner's machine and
import (docs/agents/HERMES.md, "Preservation and restore"):

    sudo omctl host hermes restore --import-prepare        # a transport key; prints its recipient
    pwsh -NoProfile -File .\\machines\\windows\\Export-HermesRestore.ps1 -Revision <commit> -Recipient <age1...> -Identity <file> -Out <dir> -Repository "<your state repository>" -Apply
    Use state_repo in /etc/om/hermes.json for the repository.

    # Preview without consuming the transport key (either target):
    sudo omctl host hermes restore --import <dir> --target scratch
    sudo omctl host hermes restore --import <dir> --target live

    # Apply to ONE target (apply consumes the transport key; run --import-prepare and export again for a second apply):
    sudo omctl host hermes restore --import <dir> --target scratch apply
    sudo omctl host hermes restore --import <dir> --target live apply

`--target scratch` verifies the copy in a new folder without touching the live Hermes. `--target live` stages and
verifies a complete copy beside the live Hermes, keeps the previous Hermes beside it, and pauses the restored Hermes
(to go back: `sudo omctl host hermes restore --rollback apply`).

Credentials and the Telegram bot token are never preserved: existing logins and pairings stay intact, or sign in and
store the token again on a rebuilt machine (`sudo omctl host hermes telegram apply`).
Jobs and deliveries of the copy come back as data only: none of them runs.
"""


class Refused(ValueError):
    pass


# ---------- git over the deploy key ----------

def git_env() -> dict:
    return {'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_TERMINAL_PROMPT': '0',
            'HOME': str(hp.PRESERVE), 'PATH': '/usr/bin', 'LANG': 'C.UTF-8', 'GIT_LFS_SKIP_SMUDGE': '1',
            'GIT_SSH_COMMAND': ('ssh -F /dev/null -i ' + str(hp.DEPLOY_KEY) + ' -o IdentitiesOnly=yes '
                                '-o UserKnownHostsFile=' + str(KNOWN_HOSTS) + ' -o StrictHostKeyChecking=yes '
                                '-o GlobalKnownHostsFile=/dev/null -o BatchMode=yes -o ConnectTimeout=20')}


def lfs_config(repo: str) -> list[str]:
    """Fixed LFS behaviour: a repository file can never redirect uploads or run hooks."""
    return ['-c', 'core.hooksPath=/dev/null', '-c', 'filter.lfs.clean=git-lfs clean -- %f',
            '-c', 'filter.lfs.smudge=git-lfs smudge -- %f', '-c', 'filter.lfs.process=git-lfs filter-process',
            '-c', 'filter.lfs.required=true', '-c', 'lfs.url=ssh://git@github.com/' + repo + '.git',
            '-c', 'user.name=OM Hermes preservation', '-c', f'user.email=om-hermes@{DEV_HOST}.invalid']


#: The git commands that reach the state repository over ssh, and so need the pinned host key.
REMOTE_COMMANDS = ('ls-remote', 'clone', 'fetch', 'push')


def git(repo, cwd, *args, check=True, timeout=300, input=None):
    if args and (args[0] in REMOTE_COMMANDS or (args[0] == 'lfs' and tuple(args[1:2]) in (('push',), ('fetch',)))):
        # Strict host checking needs the dedicated known_hosts before the first contact, on a
        # machine that has never preserved as much as on one that has.
        ensure_known_hosts()
    p = run(['git', *lfs_config(repo), *args], check=False, timeout=timeout, cwd=str(cwd) if cwd else None,
            env=git_env(), input=input, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and p.returncode:
        raise Refused('git ' + args[0] + ' failed: ' + (p.stderr or p.stdout).strip()[-300:])
    return p


def remote_url(repo: str) -> str:
    return 'git@github.com:' + repo + '.git'


def remote_head(repo, branch) -> str | None:
    p = git(repo, None, 'ls-remote', remote_url(repo), 'refs/heads/' + branch, timeout=60)
    line = p.stdout.strip().split('\t')[0] if p.stdout.strip() else ''
    return line if re.fullmatch(r'[0-9a-f]{40}', line) else None


def private(repo, timeout=20) -> bool:
    """A repository the deploy key can read but anonymous GitHub API calls cannot see is private."""
    try:
        urllib.request.urlopen(urllib.request.Request('https://api.github.com/repos/' + repo,
                                                      headers={'User-Agent': 'omctl'}), timeout=timeout)
    except urllib.error.HTTPError as e:
        return e.code == 404
    except OSError:
        raise Refused('Cannot reach api.github.com to confirm the state repository is private.')
    return False


def ensure_known_hosts() -> bool:
    """The dedicated known_hosts, holding only CE's reviewed GitHub key, before any ssh contact.

    Everything here belongs to the account that runs preservation (root; omctl requires it).
    A folder or file that is a link, not the right type, or owned by anyone else is refused, never
    followed or trusted. A regular file with other content is replaced by the reviewed line, and
    says so: a key GitHub presents is never learnt, and none is taken from the owner's ~/.ssh.
    Returns True when it wrote the file."""
    me = os.geteuid()
    try:
        st = os.lstat(hp.PRESERVE)
    except FileNotFoundError:
        hp.PRESERVE.mkdir(mode=0o700)
        st = os.lstat(hp.PRESERVE)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != me:
        raise Refused(str(hp.PRESERVE) + ' is not a folder owned by this account; nothing was contacted.')
    if stat.S_IMODE(st.st_mode) != 0o700:
        os.chmod(hp.PRESERVE, 0o700)
    wanted = hp.GITHUB_HOST_KEY + '\n'
    try:
        st = os.lstat(KNOWN_HOSTS)
    except FileNotFoundError:
        st = None
    if st is not None:
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_uid != me:
            raise Refused(str(KNOWN_HOSTS) + ' is a link, not a regular file, or not owned by this account; '
                          'remove it, then run this again. Nothing was contacted.')
        if stat.S_IMODE(st.st_mode) == 0o600 and KNOWN_HOSTS.read_text() == wanted:
            return False
        echo('Resetting ' + str(KNOWN_HOSTS) + ' to the reviewed GitHub host key.')
    atomic(KNOWN_HOSTS, wanted, 0o600)
    return True


def deploy_key_plan(settings) -> list[str]:
    if hp.DEPLOY_KEY.is_file():
        return []
    return ['No deploy key yet. preserve apply creates ' + str(hp.DEPLOY_KEY) + ' (root-only) and prints the one '
            'command that adds its public half to ' + settings['state_repo'] + ' with write access.']


def create_deploy_key(settings, rerun='sudo omctl host hermes preserve apply'):
    hp.KEYS.mkdir(mode=0o700, exist_ok=True)
    os.chmod(hp.KEYS, 0o700)
    run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-C', f'om-hermes-preserve@{DEV_HOST}', '-f', str(hp.DEPLOY_KEY)],
        stdout=subprocess.DEVNULL)
    os.chmod(hp.DEPLOY_KEY, 0o600)
    public = hp.DEPLOY_KEY.with_suffix('.pub')
    echo('Created the preservation deploy key. Add its public half, once, from an owner shell:\n\n'
         '  sudo cat ' + str(public) + ' | gh repo deploy-key add - --repo ' + settings['state_repo']
         + f' --allow-write --title om-hermes@{DEV_HOST}-' + time.strftime('%Y%m%d') + '\n\nthen rerun: ' + rerun)


# ---------- the preservation checkout ----------

def verify_origin(repo, folder):
    """Check every effective URL, including separate or additional push destinations."""
    expected = [remote_url(repo)]
    # Older checkouts have only origin. Keep the original destination even if someone edits origin later.
    binding = git(repo, folder, 'config', '--local', '--get-all', 'preserve.destination', check=False)
    if binding.returncode != 1 and (binding.returncode or binding.stdout.splitlines() != expected):
        raise Refused('The checkout belongs to another destination. Please inspect ' + str(folder) + '.')
    for options in ((), ('--push',)):
        urls = git(repo, folder, 'remote', 'get-url', *options, '--all', 'origin', check=False)
        if urls.returncode or urls.stdout.splitlines() != expected:
            raise Refused('Cached origin does not match ' + repo + '. Please inspect ' + str(folder)
                          + ' and keep it aside before retrying. Do not retarget the checkout.')
    return binding.returncode == 0


def _memory_scratch_root() -> pathlib.Path:
    """Memory-only scratch root (tmpfs): `/run/om-hermes-preserve-mem` as root (or when patched in
    tests), `/dev/shm/om-hermes-preserve-<uid>` for non-root test runs. Never falls back to disk."""
    if os.geteuid() != 0 and MEMORY_SCRATCH_ROOT == pathlib.Path('/run/om-hermes-preserve-mem'):
        root = pathlib.Path('/dev/shm') / ('om-hermes-preserve-' + str(os.geteuid()))
    else:
        root = MEMORY_SCRATCH_ROOT
    return preserve_root_dir(root, refused_cls=Refused)


def _remote_heads(repo: str) -> list[tuple[str, str]]:
    """[(branch_name, sha)] for every remote branch advertised under refs/heads/."""
    out = git(repo, None, 'ls-remote', '--heads', remote_url(repo), timeout=60).stdout
    branches = []
    for line in out.splitlines():
        sha, sep, ref = line.partition('\t')
        if sep and ref.startswith('refs/heads/') and re.fullmatch(r'[0-9a-f]{40}', sha):
            branches.append((ref[len('refs/heads/'):], sha))
    return branches


def _pin_requested_branch(repo: str, branch: str, timeout: int = 120) -> tuple[str | None, dict[str, str]]:
    """Return `(pinned_sha, all_remote_heads)` for the single requested backup branch.

    The only ancestry check: verify in a temporary memory-only bare folder (`--filter=blob:none`,
    zero file blobs transferred) that `branch` does not share history with `readable`."""
    if branch == READABLE_BRANCH:
        raise Refused('branch must not be "' + READABLE_BRANCH + '"; that branch is reserved for the reading copy.')
    ensure_known_hosts()
    all_branches = _remote_heads(repo)
    remote_map = dict(all_branches)
    branch_sha = remote_map.get(branch)
    if branch_sha is None:
        return None, remote_map
    tmp = pathlib.Path(tempfile.mkdtemp(prefix='inspect-', dir=_memory_scratch_root()))
    try:
        git(repo, tmp, 'init', '-q', '--bare')
        git(repo, tmp, 'remote', 'add', 'origin', remote_url(repo))
        git(repo, tmp, 'config', '--local', 'remote.origin.tagOpt', '--no-tags')
        refspecs = ['+' + branch_sha + ':refs/inspect/' + branch]
        readable_sha = remote_map.get(READABLE_BRANCH)
        if readable_sha:
            refspecs.append('+' + readable_sha + ':refs/inspect/' + READABLE_BRANCH)
        git(repo, tmp, 'fetch', '-q', '--no-tags', '--filter=blob:none', 'origin', *refspecs, timeout=timeout)
        git(repo, tmp, 'remote', 'remove', 'origin')
        branch_roots = set(git(repo, tmp, 'rev-list', '--max-parents=0', 'refs/inspect/' + branch).stdout.split())
        if readable_sha:
            readable_roots = set(git(repo, tmp, 'rev-list', '--max-parents=0',
                                     'refs/inspect/' + READABLE_BRANCH).stdout.split())
            if branch_roots & readable_roots:
                raise Refused('Branch "' + branch + '" shares history with the reading copy and cannot be used for backups.')
        for root in branch_roots:
            if READABLE_COMMIT_MARKER in git(repo, tmp, 'show', '-s', '--format=%B', root).stdout:
                raise Refused('Branch "' + branch + '" shares history with the reading copy and cannot be used for backups.')
        return branch_sha, remote_map
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _find_backup_branch_for_commit(repo: str, commit: str, branch: str | None = None,
                                   timeout: int = 120) -> tuple[str, str]:
    """Identify the single non-readable backup branch containing `commit` in a memory-only blob-less
    bare inspection (zero file blobs fetched). Returns `(branch_name, pinned_tip_sha)`."""
    if branch == READABLE_BRANCH:
        raise Refused('branch must not be "' + READABLE_BRANCH + '"; that branch is reserved for the reading copy.')
    ensure_known_hosts()
    all_branches = _remote_heads(repo)
    if not all_branches:
        raise Refused('Revision ' + commit[:12] + ' is not on any verified backup branch.')
    tmp = pathlib.Path(tempfile.mkdtemp(prefix='inspect-', dir=_memory_scratch_root()))
    try:
        git(repo, tmp, 'init', '-q', '--bare')
        git(repo, tmp, 'remote', 'add', 'origin', remote_url(repo))
        git(repo, tmp, 'config', '--local', 'remote.origin.tagOpt', '--no-tags')
        refspecs = ['+' + sha + ':refs/inspect/' + name for name, sha in all_branches]
        git(repo, tmp, 'fetch', '-q', '--no-tags', '--filter=blob:none', 'origin', *refspecs, timeout=timeout)
        git(repo, tmp, 'remote', 'remove', 'origin')
        roots: dict[str, set[str]] = {}
        readable_roots: set[str] = set()
        for name, _ in all_branches:
            ref = 'refs/inspect/' + name
            branch_roots = set(git(repo, tmp, 'rev-list', '--max-parents=0', ref).stdout.split())
            roots[name] = branch_roots
            if name == READABLE_BRANCH:
                readable_roots.update(branch_roots)
                continue
            for root in branch_roots:
                if READABLE_COMMIT_MARKER in git(repo, tmp, 'show', '-s', '--format=%B', root).stdout:
                    readable_roots.add(root)
        candidates: list[tuple[str, str]] = []
        for name, sha in all_branches:
            if branch is not None and name != branch:
                continue
            if name == READABLE_BRANCH or (roots[name] & readable_roots):
                continue
            ref = 'refs/inspect/' + name
            if git(repo, tmp, 'merge-base', '--is-ancestor', commit, ref, check=False).returncode == 0:
                candidates.append((name, sha))
        if not candidates:
            raise Refused('Revision ' + commit[:12] + ' is not on any verified backup branch.')
        return next(((n, s) for n, s in candidates if s == commit), candidates[0])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _clone_without_readable(repo: str, parent: pathlib.Path, name: str, commit: str,
                            branch: str | None = None, timeout: int = 600) -> pathlib.Path:
    """Create a fresh no-checkout clone at `parent / name` fetching only the single verified backup
    branch containing `commit`, pinned by SHA."""
    chosen_branch, tip_sha = _find_backup_branch_for_commit(repo, commit, branch=branch, timeout=min(timeout, 120))
    dest = parent / name
    if tip_sha == commit:
        git(repo, parent, 'clone', '-q', '--no-checkout', '--no-tags', '--single-branch', '--branch', chosen_branch,
            remote_url(repo), name, timeout=timeout)
        if git(repo, dest, 'rev-parse', 'HEAD').stdout.strip() != commit:
            shutil.rmtree(dest, ignore_errors=True)
            raise Refused('Remote branch "' + chosen_branch + '" moved before ' + commit[:12] + ' could be verified.')
        return dest
    dest.mkdir(mode=0o700)
    try:
        git(repo, dest, 'init', '-q')
        git(repo, dest, 'remote', 'add', 'origin', remote_url(repo))
        git(repo, dest, 'config', '--local', 'remote.origin.tagOpt', '--no-tags')
        git(repo, dest, 'fetch', '-q', '--no-tags', 'origin',
            '+' + tip_sha + ':refs/remotes/origin/' + chosen_branch, timeout=timeout)
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    return dest


def _init_filtered_checkout(repo: str, target: pathlib.Path, branch: str, branch_sha: str | None):
    """Create a brand-new single-branch checkout holding only `branch`, pinned by SHA."""
    target.mkdir(mode=0o700, parents=True)
    try:
        git(repo, target, 'init', '-q')
        git(repo, target, 'remote', 'add', 'origin', remote_url(repo))
        git(repo, target, 'config', '--local', 'preserve.destination', remote_url(repo))
        git(repo, target, 'config', '--local', 'preserve.filteredBranches', 'true')
        git(repo, target, 'config', '--local', 'remote.origin.tagOpt', '--no-tags')
        git(repo, target, 'config', '--local', '--replace-all', 'remote.origin.fetch',
            '+refs/heads/' + branch + ':refs/remotes/origin/' + branch)
        if branch_sha is not None:
            git(repo, target, 'fetch', '-q', '--no-tags', 'origin',
                '+' + branch_sha + ':refs/remotes/origin/' + branch, timeout=300)
    except BaseException:
        shutil.rmtree(target, ignore_errors=True)
        raise


def _checkout_needs_rebuild(repo: str, folder: pathlib.Path, branch: str) -> bool:
    """True if an existing checkout may have come from a legacy wildcard/multi-branch fetch or hold
    any ref outside the single requested backup branch."""
    marked = git(repo, folder, 'config', '--local', '--get', 'preserve.filteredBranches', check=False)
    if marked.returncode != 0 or marked.stdout.strip() != 'true':
        return True
    fetches = git(repo, folder, 'config', '--local', '--get-all', 'remote.origin.fetch', check=False).stdout.splitlines()
    if any('refs/heads/*' in line for line in fetches):
        return True
    for ref in ('refs/remotes/origin/' + READABLE_BRANCH, 'refs/heads/' + READABLE_BRANCH):
        if git(repo, folder, 'show-ref', '--verify', '-q', ref, check=False).returncode == 0:
            return True
    origin_refs = git(repo, folder, 'for-each-ref', '--format=%(refname)', 'refs/remotes/origin',
                      check=False).stdout.splitlines()
    allowed = {'refs/remotes/origin/' + branch, 'refs/remotes/origin/HEAD'}
    if any(r not in allowed for r in origin_refs):
        return True
    return False


def _ensure_checkout_disposable(repo: str, folder: pathlib.Path, branch: str, branch_sha: str | None,
                                remote_map: dict[str, str]):
    """Refuse to replace an existing checkout unless it is clean, has no pending marker, no stash,
    no local commits or tags, and no in-progress LFS scratch files."""
    if (folder == REPO_DIR and pending_path().exists()) or (folder.parent / 'pending.json').exists():
        raise Refused('Legacy backup checkout at ' + str(folder) + ' has a pending preservation marker; '
                      'inspect it before rebuilding the cache.')
    if git(repo, folder, 'status', '--porcelain', '--untracked-files=all').stdout.strip():
        raise Refused('Legacy backup checkout at ' + str(folder) + ' has uncommitted changes; inspect it before rebuilding.')
    if (git(repo, folder, 'rev-parse', '--verify', '-q', 'refs/stash', check=False).returncode == 0
            or git(repo, folder, 'stash', 'list', check=False).stdout.strip()):
        raise Refused('Legacy backup checkout at ' + str(folder) + ' has stashed changes; inspect it before rebuilding.')
    if git(repo, folder, 'for-each-ref', '--format=%(refname)', 'refs/tags').stdout.strip():
        raise Refused('Legacy backup checkout at ' + str(folder) + ' has local tags; inspect it before rebuilding.')
    local_refs = git(repo, folder, 'for-each-ref', '--format=%(objectname)%09%(refname:short)', 'refs/heads').stdout.splitlines()
    for line in local_refs:
        sha, _, name = line.partition('\t')
        if not name:
            continue
        if name == READABLE_BRANCH:
            if remote_map.get(READABLE_BRANCH) != sha:
                raise Refused('Legacy checkout at ' + str(folder) + ' has unpublished local commits on "'
                              + READABLE_BRANCH + '" (' + sha[:12] + '); inspect it before rebuilding.')
            continue
        if name != branch:
            raise Refused('Legacy checkout at ' + str(folder) + ' has local branch "' + name
                          + '" (' + sha[:12] + '); inspect it before rebuilding.')
        published = branch_sha is not None and (
            sha == branch_sha
            or git(repo, folder, 'merge-base', '--is-ancestor', sha, branch_sha, check=False).returncode == 0
        )
        if not published:
            raise Refused('Legacy checkout at ' + str(folder) + ' has unpublished local commits on "'
                          + name + '" (' + sha[:12] + '); inspect it before rebuilding.')
    if git(repo, folder, 'symbolic-ref', '-q', 'HEAD', check=False).returncode != 0:
        head = git(repo, folder, 'rev-parse', '--verify', '-q', 'HEAD', check=False).stdout.strip()
        if head:
            known = (
                (branch_sha is not None and (
                    head == branch_sha
                    or git(repo, folder, 'merge-base', '--is-ancestor', head, branch_sha, check=False).returncode == 0
                ))
                or head == remote_map.get(READABLE_BRANCH)
            )
            if not known:
                raise Refused('Legacy checkout at ' + str(folder) + ' has an unpublished detached HEAD ('
                              + head[:12] + '); inspect it before rebuilding.')
    lfs_tmp = folder / '.git/lfs/tmp'
    if lfs_tmp.is_dir() and any(p.is_symlink() or (p.is_file() and p.stat().st_size > 0) for p in lfs_tmp.rglob('*')):
        raise Refused('Legacy backup checkout at ' + str(folder) + ' has in-progress LFS temp files; inspect it before rebuilding.')


def _verify_rebuilt_and_no_local_lfs(repo: str, old_folder: pathlib.Path, staging: pathlib.Path,
                                     branch: str, branch_sha: str | None):
    """Verify the fresh checkout is complete and that old_folder holds no local-only LFS objects."""
    if not verify_origin(repo, staging):
        raise Refused('Rebuilt checkout at ' + str(staging) + ' did not verify its destination.')
    if git(repo, staging, 'config', '--local', '--get', 'preserve.filteredBranches', check=False).stdout.strip() != 'true':
        raise Refused('Rebuilt checkout at ' + str(staging) + ' is missing its single-branch marker.')
    for ref in ('refs/remotes/origin/' + READABLE_BRANCH, 'refs/heads/' + READABLE_BRANCH):
        if git(repo, staging, 'show-ref', '--verify', '-q', ref, check=False).returncode == 0:
            raise Refused('Rebuilt checkout unexpectedly contains ' + ref + '.')
    if branch_sha is not None:
        got = git(repo, staging, 'rev-parse', '--verify', '-q', 'refs/remotes/origin/' + branch,
                  check=False).stdout.strip()
        if got != branch_sha:
            raise Refused('Rebuilt checkout did not land on the pinned commit ' + branch_sha[:12] + '.')
    lfs_dir = old_folder / '.git/lfs/objects'
    if lfs_dir.is_dir():
        published_oids = set(_folder_pointer_sizes(repo, staging))
        for entry in lfs_dir.rglob('*'):
            if entry.is_symlink() or (entry.is_file() and (not re.fullmatch(r'[0-9a-f]{64}', entry.name)
                                                            or entry.name not in published_oids)):
                raise Refused('Legacy backup checkout at ' + str(old_folder) + ' has local-only LFS object '
                              + entry.name[:16] + '; inspect it before rebuilding.')


def checkout(repo, branch, folder=None) -> pathlib.Path:
    """The root-only working copy, at the remote's main; created on first use. `folder` is another
    root-only working copy of the same repository (OM Browser's, for its own branch).
    Holds ONLY the single requested backup branch pinned by SHA; rebuilds a clean legacy checkout
    from scratch after verifying the fresh checkout and confirming no local-only state exists."""
    if branch == READABLE_BRANCH:
        raise Refused('branch must not be "' + READABLE_BRANCH + '"; that branch is reserved for the reading copy.')
    folder = folder or REPO_DIR
    ensure_known_hosts()
    existing = (folder / '.git').is_dir()
    if not existing:
        if folder.exists():
            raise Refused(str(folder) + ' exists but is not a checkout; inspect it, it is never overwritten.')
        branch_sha, _ = _pin_requested_branch(repo, branch)
        _init_filtered_checkout(repo, folder, branch, branch_sha)
        return folder
    if not verify_origin(repo, folder):
        # An old checkout has no binding. Editing origin must not make local history
        # eligible for reconciliation at a new destination, including on a later branch switch.
        local = git(repo, folder, 'for-each-ref', '--format=%(objectname)%09%(refname)', 'refs/heads').stdout
        remote = git(repo, None, 'ls-remote', '--heads', remote_url(repo), timeout=60).stdout
        if not local or not set(local.splitlines()).issubset(remote.splitlines()):
            raise Refused('Cannot match legacy checkout history to ' + repo + '. Please inspect '
                          + str(folder) + ' and keep it aside before retrying.')
        git(repo, folder, 'config', '--local', 'preserve.destination', remote_url(repo))
    branch_sha, remote_map = _pin_requested_branch(repo, branch)
    if _checkout_needs_rebuild(repo, folder, branch):
        _ensure_checkout_disposable(repo, folder, branch, branch_sha, remote_map)
        staging = folder.parent / (folder.name + '.rebuild-' + uuid.uuid4().hex[:8])
        _init_filtered_checkout(repo, staging, branch, branch_sha)
        try:
            _verify_rebuilt_and_no_local_lfs(repo, folder, staging, branch, branch_sha)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        old = folder.parent / (folder.name + '.old-' + uuid.uuid4().hex[:8])
        os.rename(folder, old)
        try:
            os.rename(staging, folder)
        except BaseException:
            if not folder.exists() and old.exists():
                os.rename(old, folder)
            shutil.rmtree(staging, ignore_errors=True)
            raise
        shutil.rmtree(old, ignore_errors=True)
        return folder
    git(repo, folder, 'config', '--local', 'remote.origin.tagOpt', '--no-tags')
    git(repo, folder, 'config', '--local', '--replace-all', 'remote.origin.fetch',
        '+refs/heads/' + branch + ':refs/remotes/origin/' + branch)
    if branch_sha is not None:
        git(repo, folder, 'fetch', '-q', '--no-tags', 'origin',
            '+' + branch_sha + ':refs/remotes/origin/' + branch, timeout=300)
    keep_refs = {'refs/remotes/origin/' + branch} if branch_sha is not None else set()
    listed = git(repo, folder, 'for-each-ref', '--format=%(refname)', 'refs/remotes/origin')
    for old_ref in listed.stdout.splitlines():
        if old_ref not in keep_refs:
            git(repo, folder, 'update-ref', '--no-deref', '-d', old_ref)
    return folder


def _sizes(repo, blobs, folder=None) -> dict[str, int]:
    sizes = {}
    if blobs:
        out = git(repo, folder or REPO_DIR, 'cat-file', '--batch', input='\n'.join(blobs) + '\n').stdout
        for m in re.finditer(r'oid sha256:([0-9a-f]{64})\nsize (\d+)', out):
            sizes[m[1]] = int(m[2])
    return sizes


def lfs_payload(path) -> bool:
    """An encrypted LFS payload of any lane: Hermes's payload/*.age, OM Browser's om-browser/payload/*.age.
    GitHub meters the repository's LFS as one, so every lane counts against the same cap."""
    return path.endswith('.age') and (path.startswith('payload/') or '/payload/' in path)


def _folder_pointer_sizes(repo, folder) -> dict[str, int]:
    """Every distinct LFS object referenced in `folder`'s own local history, from pointer files."""
    p = git(repo, folder, 'rev-list', '--objects', '--all', check=False)
    blobs = []
    for line in p.stdout.splitlines():
        oid, _, path = line.partition(' ')
        if lfs_payload(path):
            blobs.append(oid)
    return _sizes(repo, blobs, folder)


def pointer_sizes(repo, folder=None) -> dict[str, int]:
    """Every distinct LFS object referenced anywhere in history across backup lanes.

    Reads the single-branch on-disk checkout first, then inspects any other remote branches in a
    temporary memory-only `--filter=blob:none` folder (fetching only `.age` LFS pointer blobs,
    never note blobs) and removes that memory folder immediately afterwards."""
    folder = folder or REPO_DIR
    sizes = _folder_pointer_sizes(repo, folder)
    local_origin = {
        r[len('refs/remotes/origin/'):]
        for r in git(repo, folder, 'for-each-ref', '--format=%(refname)', 'refs/remotes/origin',
                     check=False).stdout.splitlines()
        if r.startswith('refs/remotes/origin/')
    }
    other = [(name, sha) for name, sha in _remote_heads(repo)
             if name != READABLE_BRANCH and name not in local_origin]
    if not other:
        return sizes
    tmp = pathlib.Path(tempfile.mkdtemp(prefix='lfs-', dir=_memory_scratch_root()))
    try:
        git(repo, tmp, 'init', '-q', '--bare')
        git(repo, tmp, 'remote', 'add', 'origin', remote_url(repo))
        git(repo, tmp, 'config', '--local', 'remote.origin.tagOpt', '--no-tags')
        refspecs = ['+' + sha + ':refs/remotes/origin/' + name for name, sha in other]
        git(repo, tmp, 'fetch', '-q', '--no-tags', '--filter=blob:none', 'origin', *refspecs, timeout=120)
        p = git(repo, tmp, 'rev-list', '--objects', '--missing=allow-any', '--all', check=False)
        blobs = [oid for line in p.stdout.splitlines()
                 for oid, _, path in (line.partition(' '),) if lfs_payload(path)]
        if blobs:
            sizes.update(_sizes(repo, blobs, tmp))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return sizes


def commit_objects(repo, commit, folder=None, paths=('payload',)) -> dict[str, int]:
    """{oid: size} of the LFS objects one commit's tree references under `paths`."""
    p = git(repo, folder or REPO_DIR, 'ls-tree', '-r', commit, '--', *paths)
    return _sizes(repo, [line.split()[2] for line in p.stdout.splitlines()
                         if len(line.split()) >= 4 and line.split('\t')[-1].endswith('.age')], folder)


def uploads_path() -> pathlib.Path:
    """Every LFS object a push was ever attempted for, with its size. GitHub keeps an object that
    arrived even when the commit naming it never landed (a push refused after the upload, a lost
    answer), and never frees it; no commit references such an object, so history alone misses it."""
    return hp.PRESERVE / 'lfs-uploads.json'


def read_uploads() -> dict[str, int]:
    try:
        doc = json.loads(uploads_path().read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise Refused(str(uploads_path()) + ' is unreadable, so LFS storage cannot be accounted; inspect it. '
                      'Nothing was published.') from None
    objects = doc.get('objects') if isinstance(doc, dict) else None
    return {k: v for k, v in objects.items() if re.fullmatch(r'[0-9a-f]{64}', k) and type(v) is int} \
        if isinstance(objects, dict) else {}


def note_uploads(objects: dict):
    """Recorded before an upload starts, so an object that arrives is counted even if nothing after it does."""
    known = read_uploads()
    if all(known.get(k) == v for k, v in objects.items()):
        return
    known.update(objects)
    atomic(uploads_path(), json.dumps({'schema': 1, 'objects': known}, indent=1, sort_keys=True) + '\n', 0o600)


def lfs_usage(repo, staged=None, folder=None) -> dict:
    """LFS storage as GitHub counts it, accounted conservatively (#62 §0.7): every distinct object
    any commit references, plus every object an upload was attempted for that no commit references.
    Uploads attempted from another machine are not known here."""
    referenced = dict(pointer_sizes(repo, folder), **(staged or {}))
    unreferenced = {k: v for k, v in read_uploads().items() if k not in referenced}
    return {'referenced': sum(referenced.values()), 'unreferenced': sum(unreferenced.values()),
            'unreferenced_objects': len(unreferenced), 'total': sum(referenced.values()) + sum(unreferenced.values())}


def require_lfs_headroom(repo, cap, objects):
    usage = lfs_usage(repo, objects)
    if usage['total'] > cap:
        raise Refused('Publishing would bring LFS storage to ' + str(usage['total']) + ' bytes (' + str(usage['unreferenced'])
                      + ' of them in uploads no commit names), over lfs_cap_bytes '
                      + str(cap) + '. Nothing was pushed. GitHub never frees LFS storage, so review the budget '
                      'before raising the cap.')
    return usage


# ---------- where preservation stops, and what it leaves ----------

#: What a failure at each phase leaves, as the refusal says it. Each is resumable: the next
#: preserve apply starts from it, and main never names a commit whose objects did not arrive.
LEFT = {'unchanged': 'Nothing was committed or published; main is unchanged.',
        'committed': 'The commit is kept locally and main is unchanged. The next preserve apply checks the '
                     'recipient and storage budget before it retries.',
        'unverified': 'main holds the new commit, not yet read back; the next preserve apply reads it back first.'}
DISK_FULL = re.compile(r'No space left on device|Disk quota exceeded', re.I)
#: GitHub's answer when an upload would exceed the account's LFS storage or bandwidth.
LFS_QUOTA = re.compile(r'over (?:its|the) data quota|purchase more data packs|exceeded (?:its|the) (?:LFS|data|storage) quota',
                       re.I)


class Stopped(Refused):
    """Preservation stopped at a named phase, leaving a named, resumable state."""

    def __init__(self, phase_name, left, why):
        self.phase, self.left = phase_name, left
        super().__init__('Preservation stopped at ' + phase_name + ': ' + why + '. ' + LEFT[left])


def stop(phase_name, left, why):
    with contextlib.suppress(OSError):          # on a full disk the row may not fit either
        record({'result': 'stopped', 'phase': phase_name, 'left': left, 'reason': why[:300]})
    raise Stopped(phase_name, left, why)


@contextlib.contextmanager
def phase(name, left, every=False):
    """Preservation stops at this phase by name, saying what it left: on a full disk always, and on
    any failure when `every`, because what it leaves is then the same whatever the cause."""
    try:
        yield
    except Stopped:
        raise
    except (OSError, Refused) as e:
        if isinstance(e, OSError) and e.errno in (errno.ENOSPC, errno.EDQUOT):
            why = 'the disk is full (' + os.strerror(e.errno) + (', ' + str(e.filename) if e.filename else '') + ')'
        elif isinstance(e, Refused) and DISK_FULL.search(str(e)):
            why = 'the disk is full (' + str(e)[-240:] + ')'
        elif every:
            why = str(e)[-300:] if isinstance(e, Refused) else type(e).__name__ + ': ' + str(e)[-240:]
        else:
            raise
        stop(name, left, why)


def pending_path() -> pathlib.Path:
    """The commit a push may have landed that is not yet read back and recorded."""
    return hp.PRESERVE / 'publishing.json'


def read_pending(path, repo, branch):
    """An interrupted publish must never be consumed by a different destination."""
    try:
        marker = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        marker = None
    if (not isinstance(marker, dict) or marker.get('repo') != repo or marker.get('branch') != branch
            or not isinstance(marker.get('commit'), str) or not re.fullmatch(r'[0-9a-f]{40}', marker['commit'])):
        raise Refused('Pending backup cannot be matched to ' + repo + ' ' + branch + '. Please inspect '
                      + str(path) + ' and its checkout before retrying.')
    return marker


def clear_pending():
    with contextlib.suppress(FileNotFoundError):
        pending_path().unlink()


def previous_manifest(repo, head) -> dict:
    """Read proof from the selected published tree, including after an interrupted first write."""
    if not head or _tree_entry(repo, REPO_DIR, head, 'manifest.json') != ('100644', 'blob'):
        return {}
    try:
        manifest = json.loads(_blob(repo, REPO_DIR, head, 'manifest.json'))
    except json.JSONDecodeError:
        return {}
    return manifest if isinstance(manifest, dict) else {}


# ---------- plan ----------

def preflight(settings, *, network=True) -> dict:
    """Everything preserve apply checks before it captures anything."""
    problems = []
    if not settings['age_recipient']:
        problems.append('age_recipient is not set in /etc/om/hermes.json (the public half of your '
                        'off-machine recovery identity).')
    if settings['lfs_cap_bytes'] is None:
        problems.append('lfs_cap_bytes is not set in /etc/om/hermes.json: set it only after confirming '
                        'the GitHub LFS budget allows no overage. Unknown capacity refuses publication.')
    if settings.get('branch') == READABLE_BRANCH:
        problems.append('branch must not be "' + READABLE_BRANCH + '"; that branch is reserved for the reading copy.')
    problems += deploy_key_plan(settings)
    result = {'repo': settings['state_repo'], 'branch': settings['branch'], 'problems': problems,
              'remote_head': None, 'private': None}
    if not settings['state_repo']:
        problems.append('Set state_repo in ' + str(hp.SETTINGS) + ' before preservation.')
        return result
    if network and not deploy_key_plan(settings):
        try:
            result['private'] = private(settings['state_repo'])
            if not result['private']:
                problems.append(settings['state_repo'] + ' is visible to anonymous API calls; it must be private.')
            result['remote_head'] = remote_head(settings['state_repo'], settings['branch'])
        except Refused as e:
            problems.append(str(e))
    return result


def inventory_as_hermes() -> dict:
    import om_hermes_update as upd
    rc, out, err = upd.as_hermes(['/usr/bin/python3', '-I', str(INSTALLED / 'bin/om-assist-state'), 'inventory'],
                                 extra=['PrivateNetwork=yes'], timeout=300)
    try:
        return json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise Refused('The Hermes state inventory failed (exit code ' + str(rc) + ').') from None


def unreadable(names) -> str:
    """How many files could not be read, for a message. Their names go only into one file for root, replaced at each
    run and removed when there is nothing to name."""
    path = hp.STATE / 'preserve-unreadable.txt'
    if not names:
        path.unlink(missing_ok=True)
        return ''
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic(path, ''.join(json.dumps(str(name)) + '\n' for name in names), 0o600)
    return str(len(names)) + ' file(s) or folder(s) cannot be backed up or restored; their names are in ' + str(path) + ' (only root can read it)'


def render_inventory(inv) -> list[str]:
    counts, sizes = {}, {}
    for row in inv.get('rows', []):
        counts[row['class']] = counts.get(row['class'], 0) + 1
        sizes[row['class']] = sizes.get(row['class'], 0) + row['bytes']
    names = {'personal': 'persona, memories, skills and scripts (encrypted)', 'db': 'history databases (encrypted)',
             'sessions': 'session files (encrypted)', 'supporting': 'other supporting files (encrypted)',
             'excluded': 'excluded (credentials, pairing, caches, logs, runtime)'}
    return ['  ' + names[k].ljust(56) + str(counts[k]).rjust(6) + ' files ' + str(sizes[k] // 1024).rjust(9) + ' KiB'
            for k in names if k in counts]


def preserve_main(do_apply) -> int:
    import om_hermes_update as upd
    settings = preserve_state_settings(refused_cls=Refused)
    if upd.account() is None:
        raise Refused('OM Hermes is not installed; nothing to preserve.')
    pre = preflight(settings)
    inv = inventory_as_hermes()
    echo('OM Hermes PRESERVATION ' + ('' if do_apply else 'PLAN'))
    echo('  Destination          ' + settings['state_repo'] + ' ' + settings['branch']
         + ' (' + ('private' if pre['private'] else 'privacy NOT_TESTED' if pre['private'] is None else 'PUBLIC') + ')')
    echo('  Remote branch        ' + str(pre['remote_head'] or 'unknown'))
    echo('  Recovery recipient   ' + (settings['age_recipient'][:12] + '…' if settings['age_recipient'] else 'not set'))
    used = None
    if (REPO_DIR / '.git').is_dir():
        try:
            verify_origin(settings['state_repo'], REPO_DIR)
            used = lfs_usage(settings['state_repo'])
        except (Refused, OSError):
            used = None
    echo('  LFS used / cap       ' + (str(used['total']) + ' bytes' if used is not None else 'unknown until the first preserve')
         + ' / ' + (str(settings['lfs_cap_bytes']) + ' bytes' if settings['lfs_cap_bytes'] else 'not set'))
    if used and used['unreferenced']:
        echo('  LFS not referenced   ' + str(used['unreferenced']) + ' bytes in ' + str(used['unreferenced_objects'])
             + ' upload(s) no commit names (counted: GitHub keeps them)')
    for line in render_inventory(inv):
        echo(line)
    problem = unreadable(inv.get('errors')) or inv.get('error')
    if problem:
        pre['problems'].append(problem + '. The preservation would be incomplete.')
    for p in pre['problems']:
        echo('  ✕ ' + p)
    if not do_apply:
        echo('\nNo changes made. ' + ('Resolve the items above, then run ' if pre['problems'] else 'Run ')
             + 'sudo omctl host hermes preserve apply')
        return 1 if pre['problems'] else 0
    if deploy_key_plan(settings):
        create_deploy_key(settings)
        return 1
    if pre['problems']:
        raise Refused('Preservation refused; nothing was captured or published.')
    return apply(settings, pre)


# ---------- apply ----------

def apply(settings, pre) -> int:
    import om_hermes_update as upd
    repo, branch = settings['state_repo'], settings['branch']
    if branch == READABLE_BRANCH:
        raise Refused('branch must not be "' + READABLE_BRANCH + '"; that branch is reserved for the reading copy.')
    with upd.management():
        if upd.chats():
            raise Refused('A Hermes chat is open; end it before preserving.')
        pending = read_pending(pending_path(), repo, branch)
        with phase('checkout', 'unchanged'):
            checkout(repo, branch)
        head = pre['remote_head']
        ref = 'refs/heads/' + branch
        local = git(repo, REPO_DIR, 'rev-parse', '--verify', '-q', ref, check=False).stdout.strip() or None
        if pending:
            resume(repo, branch, head, pending['commit'], local)
        if local and local != head:
            reconcile(repo, branch, local, head, settings['age_recipient'], settings['lfs_cap_bytes'])
            head = remote_head(repo, branch)
        if head:
            git(repo, REPO_DIR, 'checkout', '-q', '-B', branch, head)
            git(repo, REPO_DIR, 'reset', '-q', '--hard', head)
        elif git(repo, REPO_DIR, 'symbolic-ref', 'HEAD').stdout.strip() != ref:
            if git(repo, REPO_DIR, 'ls-files').stdout:
                raise Refused('Please inspect ' + str(REPO_DIR) + ' before starting a different branch.')
            git(repo, REPO_DIR, 'symbolic-ref', 'HEAD', ref)
        ident = uuid.uuid4().hex[:12]
        staging = STAGING / ident
        try:
            with phase('capture', 'unchanged'):
                result = capture(staging, settings['age_recipient'], capture_previous(repo, head))
            rc = publish(repo, branch, head, staging, result, settings)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    if rc == 0:
        sys.stdout.flush()
        try:
            update_readable_copy(settings)
        except (_ReadableStopped, Exception) as e:  # noqa: BLE001 - a fault in the reading copy never stops or changes a backup
            echo('  ! Reading copy not published (' + type(e).__name__ + '); the encrypted backup is complete.')
    return rc


def _commit_time(repo, commit) -> str:
    result = git(repo, REPO_DIR, 'show', '-s', '--format=%cI', commit, check=False)
    if not result.returncode and result.stdout.strip():
        return result.stdout.strip()
    return iso_now().isoformat()


def resume(repo, branch, head, commit, local):
    """Finish what an earlier preserve apply left between its push and its record: a commit main
    already holds is read back and recorded now; one main does not hold never landed, and the
    reconcile that follows publishes it if it is still local."""
    landed = bool(head) and bool(commit) and (commit == head or git(
        repo, REPO_DIR, 'merge-base', '--is-ancestor', commit, head, check=False).returncode == 0)
    if landed:
        echo('Reading back ' + commit[:12] + ', which an earlier preserve apply published but did not read back ...')
        with phase('readback', 'unverified', every=True):
            readback(repo, commit)
        with phase('record', 'unverified', every=True):
            record({'result': 'published', 'commit': commit, 'repo': repo, 'resumed': 'readback',
                    'branch': branch, 'copied_at': _commit_time(repo, commit)})
        clear_pending()
    elif commit != local:
        raise Refused('Pending preservation is absent from the branch. Please inspect ' + str(pending_path()) + '.')


def capture(staging, recipient, previous) -> dict:
    """Pause only om-hermes.service for a consistent capture and resume it before uploading."""
    import om_hermes_update as upd
    ids = upd.account()
    staging.mkdir(parents=True, mode=0o700)
    os.chown(staging, *ids)
    prev = staging / 'previous.json'
    prev.write_text(json.dumps(previous))
    os.chown(prev, *ids)
    was_active = upd.running()['state'] in RUNNING
    if was_active:
        echo('Pausing om-hermes.service for a consistent capture (Orca is not touched) ...')
        run(['systemctl', 'stop', hp.UNIT], timeout=120)
    try:
        rc, out, err = upd.as_hermes(['/usr/bin/python3', '-I', str(INSTALLED / 'bin/om-assist-state'), 'capture',
                                      str(staging), recipient, str(prev)],
                                     extra=['BindPaths=' + str(staging), 'PrivateNetwork=yes'], timeout=1800,
                                     kind='snapshot')
    finally:
        if was_active:
            run(['systemctl', 'start', hp.UNIT], check=False, timeout=120)
            echo('Resumed om-hermes.service before uploading.')
    try:
        result = json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        full = DISK_FULL.search(err + out)
        raise Refused('The capture failed (exit code ' + str(rc) + ')' + (': ' + full[0] if full else '') + '.') from None
    problem = unreadable(result.get('errors') or result.get('names')) or result.get('error')
    if rc or problem or result.get('complete') is not True:
        raise Refused('Capture incomplete; nothing was published: ' + str(problem)[:400] + '.')
    if result.get('search') is False:
        echo('! In this backup ' + NO_SEARCH + '.')
    return result


def read_regular(path: pathlib.Path, limit=512 * 1024**2) -> bytes:
    """A regular file of the owner's export or of root, never through a link."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Refused('Not a regular file in the capture: ' + str(path))
        with os.fdopen(fd, 'rb', closefd=False) as f:
            data = f.read(limit + 1)
    finally:
        os.close(fd)
    if len(data) > limit:
        raise Refused('Capture file too large: ' + str(path))
    return data


def staged(staging, name=None, limit=512 * 1024**2):
    """The one way root takes anything from the folder om-hermes wrote: opened step by step from the folder's own
    handle, never through a link, and only a plain file of that account with one name. Without `name`: the names."""
    handles, flags = [], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        handles.append(os.open(staging, flags))
        handles.append(os.open('payload', flags, dir_fd=handles[0]))
        if name is None:
            return set(os.listdir(handles[1]))
        info = os.stat(name, dir_fd=handles[1], follow_symlinks=False)
        data, problem = read_regular_file(handles[1], name, limit)
        if data is None or info.st_nlink != 1 or info.st_uid != os.fstat(handles[0]).st_uid:
            raise Refused('The capture left no plain file for ' + name + ' (' + (problem or 'shared') + ').')
        return data
    except OSError as e:
        raise Refused('The capture left its parts unreadable (' + type(e).__name__ + '); nothing was published.') from None
    finally:
        for handle in handles:
            os.close(handle)


def capture_previous(repo, head) -> dict:
    """The published recipient fingerprint and the parts that may be reused: only of a version 3 manifest, and only
    where the published pointer names the very object the manifest records. Every other part is sealed again."""
    import om_hermes_state as state
    prev = previous_manifest(repo, head)
    proven = {}
    for name, c in prev['components'].items() if state.copy_problem(prev) is None else ():
        pointer = POINTER.fullmatch(git(repo, REPO_DIR, 'show', head + ':' + c['file'], check=False).stdout)
        if pointer and (pointer[1], int(pointer[2])) == (c['sha256'], c['bytes']):
            proven[name] = c
    return {'components': proven, 'recipient_sha256': prev.get('recipient_sha256')}


def manifest_of(parts, recipient_sha256) -> dict:
    """No timestamps: an unchanged state must produce an unchanged manifest. Version 3 (os#263): four encrypted parts
    and no name of a file, a folder, a database or a link, because names can carry identities."""
    return {'schema_version': 3, 'layout': 'payload/*.tar.zst.age (Git LFS)', 'recipient_sha256': recipient_sha256,
            'components': {name: {key: c.get(key) for key in ('file', 'digest', 'bytes', 'files', 'sha256')}
                           for name, c in sorted(parts.items())}}


#: How every file of age starts. Root cannot look inside a part, but it never uploads one that was not encrypted.
AGE_HEADER = b'age-encryption.org/v1\n-> '


def publish(repo, branch, head, staging, result, settings) -> int:
    # Everything the capture sent is checked, and the manifest built, before the repository
    # changes: a refusal leaves it as it was.
    import om_hermes_state as state
    previous, parts = capture_previous(repo, head), result.get('components')
    recipient_sha256, payload = hp.recipient_sha256(settings['age_recipient']), {}
    if not isinstance(parts, dict) or set(parts) != set(state.PARTS) or not all(isinstance(c, dict) for c in parts.values()):
        raise Refused('The capture sent a malformed answer; nothing was published.')
    for name, c in parts.items():
        if c.get('reused'):
            if previous.get('recipient_sha256') != recipient_sha256:
                raise Refused('Cannot reuse component ' + name
                              + ' without proof of its recovery recipient; nothing was published.')
            prior = previous['components'].get(name)
            if prior is None or any(prior[key] != c.get(key) for key in ('digest', 'file', 'files')):
                raise Refused('Component ' + name + ' was marked unchanged but the published copy is missing.')
            c.update(bytes=prior['bytes'], sha256=prior['sha256'])
    manifest = manifest_of(parts, recipient_sha256)
    if state.copy_problem(manifest):
        raise Refused('The capture sent a malformed answer; nothing was published.')
    for name, c in parts.items():
        if c.get('reused'):
            continue
        data = payload[c['file']] = staged(staging, c['file'][len('payload/'):])
        if not data.startswith(AGE_HEADER):
            raise Refused('The part ' + name + ' is not encrypted; nothing was published.')
        if (c['bytes'], c['sha256']) != (len(data), hashlib.sha256(data).hexdigest()):
            raise Refused('The part ' + name + ' is not the file the capture sealed; nothing was published.')
    if {'payload/' + name for name in staged(staging)} != set(payload):
        raise Refused('The capture left other files than its parts; nothing was published.')
    texts = {'manifest.json': json.dumps(manifest, indent=2, sort_keys=True) + '\n', 'README.md': README_TEXT,
             'RESTORE.md': RESTORE_TEXT, '.gitattributes': LFS_PATTERN}
    commit = None
    try:
        with phase('write', 'unchanged'):
            if (REPO_DIR / 'readable').exists():
                shutil.rmtree(REPO_DIR / 'readable')
            (REPO_DIR / 'payload').mkdir(exist_ok=True)
            keep = {c['file'] for c in parts.values()}
            for p in (REPO_DIR / 'payload').iterdir():
                if 'payload/' + p.name not in keep:
                    p.unlink()
            for rel, data in payload.items():
                (REPO_DIR / rel).write_bytes(data)
            for rel, text in texts.items():
                atomic(REPO_DIR / rel, text, 0o644)
            git(repo, REPO_DIR, 'add', '-u')        # never a file that only lies here: a commit shows it to GitHub
            git(repo, REPO_DIR, 'add', '-f', '--', *texts, 'payload')       # an ignore rule never drops a part
            index = {rel: git(repo, REPO_DIR, 'show', ':' + rel, check=False).stdout for rel in [*texts, *keep]}
            pointers = {rel: POINTER.fullmatch(index[rel]) for rel in keep}
            if any(index[rel] != text for rel, text in texts.items()) or not all(
                    pointers[c['file']] and (pointers[c['file']][1], int(pointers[c['file']][2])) == (c['sha256'], c['bytes'])
                    for c in parts.values()):
                raise Refused('What Git would commit is not what was checked; nothing was published.')
            new = git(repo, REPO_DIR, 'diff', '--cached', '--name-only', '--no-renames', '--diff-filter=A', '-z').stdout
            loose = {*new.split('\0')} - {'', *texts, *keep}
            if loose:
                raise Refused(str(len(loose)) + ' file(s) in ' + str(REPO_DIR) + ' are not part of the backup; nothing was '
                              'published. Please inspect it.')
            if git(repo, REPO_DIR, 'diff', '--cached', '--quiet', check=False).returncode != 0:
                staged_sizes = {c['sha256']: c['bytes'] for c in parts.values() if c['file'] in payload}
                usage = require_lfs_headroom(repo, settings['lfs_cap_bytes'], staged_sizes)
                message = ('Preserve OM Hermes state ' + iso_now().strftime('%Y-%m-%d %H:%M UTC') + '\n\n'
                           + str(len(parts)) + ' encrypted parts (' + str(len(payload)) + ' changed).\n'
                           'Written by omctl host hermes preserve apply.\n')
                git(repo, REPO_DIR, 'commit', '-q', '-F', '-', input=message)
                commit = git(repo, REPO_DIR, 'rev-parse', 'HEAD').stdout.strip()
    except BaseException:
        reset_checkout(repo, head)
        raise
    if commit is None:
        record({'result': 'no-change', 'commit': head, 'repo': repo,
                'branch': branch, 'copied_at': iso_now().isoformat()})
        echo('✓ No change since the last preservation (' + str(head)[:12] + '); nothing was committed or pushed.')
        return 0
    deliver(repo, branch, commit, head, {'result': 'published', 'commit': commit, 'repo': repo,
                                         'branch': branch, 'copied_at': _commit_time(repo, commit),
                                         'lfs_total_bytes': usage['total'], 'lfs_unreferenced_bytes': usage['unreferenced'],
                                         'changed_components': sorted(payload)})
    echo('✓ Preserved to ' + repo + ' ' + branch + ' at ' + commit[:12] + '; commit and encrypted objects read back.')
    echo('  LFS storage now about ' + str(usage['total'] // 1024**2) + ' MiB of ' + str(settings['lfs_cap_bytes'] // 1024**2)
         + ' MiB.')
    return 0


def reset_checkout(repo, head):
    """Back to the published state after a failed write, so the next preserve apply starts clean.
    What the attempt wrote goes first (each publish rewrites both trees, and LFS keeps its scratch
    files in .git/lfs/tmp): on a full disk, git has no room to reset until it is gone (found on a
    real full tmpfs). Then the tracked files come back and anything untracked goes."""
    for rel in ('readable', 'payload', '.git/lfs/tmp'):
        shutil.rmtree(REPO_DIR / rel, ignore_errors=True)
    git(repo, REPO_DIR, 'reset', '-q', '--hard', head or 'HEAD', check=False)
    git(repo, REPO_DIR, 'clean', '-q', '-f', '-d', check=False)


def deliver(repo, branch, commit, expected, row):
    """Push one commit, read it back, record it. The marker is written before the push can land and
    removed only once the read-back is recorded, so the next preserve apply finishes a failure in
    between instead of leaving main unverified."""
    with phase('push', 'committed'):
        atomic(pending_path(), json.dumps({'repo': repo, 'branch': branch, 'commit': commit}) + '\n', 0o600)
        push(repo, branch, commit, expected)
    with phase('readback', 'unverified', every=True):
        readback(repo, commit)
    with phase('record', 'unverified', every=True):
        record(row)
    clear_pending()


def push(repo, branch, commit, expected):
    """LFS objects first, each counted before it can arrive, then a fast-forward push; a lost answer
    is settled by reading the remote. A quota refusal is named: nothing is bought or cleaned up."""
    with phase('lfs-push', 'committed'):
        note_uploads(commit_objects(repo, commit))
        p = git(repo, REPO_DIR, 'lfs', 'push', 'origin', branch, check=False, timeout=1800)
        if p.returncode:
            text = (p.stderr or p.stdout).strip()
            if LFS_QUOTA.search(text):
                stop('lfs-push', 'committed', 'GitHub refused the upload for the account\'s LFS quota (lfs-quota: '
                     + text[-200:] + '). Objects that arrived before the refusal count as uploads no commit names; '
                     'nothing is bought or cleaned up automatically')
            raise Refused('git lfs failed: ' + text[-300:])
    p = git(repo, REPO_DIR, 'push', 'origin', commit + ':refs/heads/' + branch, check=False, timeout=600)
    if p.returncode == 0:
        return
    if re.search(r'non-fast-forward|fetch first|\[rejected\]', p.stderr):
        clear_pending()
        # Drop the local commit, so the next preserve starts from the remote instead of
        # reporting a divergence every time.
        if expected:
            git(repo, REPO_DIR, 'reset', '-q', '--hard', expected, check=False)
        else:
            # An empty remote gained a branch meanwhile: take what is there now.
            git(repo, REPO_DIR, 'fetch', '-q', '--no-tags', 'origin',
                '+refs/heads/' + branch + ':refs/remotes/origin/' + branch, check=False)
            git(repo, REPO_DIR, 'reset', '-q', '--hard', 'origin/' + branch, check=False)
        raise Refused('The state repository main moved since ' + (str(expected)[:12] if expected else 'it was empty')
                      + '. Nothing was overwritten; '
                      'inspect the new commits, then preserve again.')
    now = remote_head(repo, branch)
    if now == commit:
        return
    raise Refused('The push outcome is uncertain (' + p.stderr.strip()[-200:] + '); main is ' + str(now)[:12] + '. '
                  'Nothing is reported as published. Rerun preserve apply: it reconciles this commit first.')


def reconcile(repo, branch, local, remote, recipient, cap):
    """A local commit the remote does not show: an earlier push that failed or lost its answer."""
    if remote == local:
        return
    if remote and git(repo, REPO_DIR, 'merge-base', '--is-ancestor', local, str(remote), check=False).returncode == 0:
        return          # main already holds it, and more since (an owner's commit on top): nothing to publish
    known = git(repo, REPO_DIR, 'merge-base', '--is-ancestor', str(remote), local, check=False).returncode == 0 \
        if remote else True
    if not known:
        raise Refused('The local preservation commit ' + local[:12] + ' and remote main ' + str(remote)[:12]
                      + ' diverged. Inspect ' + str(REPO_DIR) + '; nothing is overwritten.')
    try:
        manifest = json.loads(_blob(repo, REPO_DIR, local, 'manifest.json'))
    except (Refused, ValueError):
        manifest = None
    if not isinstance(manifest, dict) or manifest.get('recipient_sha256') != hp.recipient_sha256(recipient):
        raise Refused('Unpublished preservation ' + local[:12] + ' cannot be proved to use the configured recovery '
                      'recipient. Nothing was pushed. Keep ' + str(REPO_DIR) + ' and any ' + str(pending_path())
                      + ' together for inspection.')
    for commit in git(repo, REPO_DIR, 'rev-list', local, *(['^' + str(remote)] if remote else [])).stdout.split():
        if previous_manifest(repo, commit).get('schema_version') != 3:
            raise Refused('Unpublished backup ' + commit[:12] + ' is in the old form, which GitHub could read in part. Nothing '
                          'was pushed. This is a case for the OS lead; keep ' + str(REPO_DIR) + ' as it is.')
    require_lfs_headroom(repo, cap, commit_objects(repo, local))
    echo('Reconciling unpublished preservation commit ' + local[:12] + ' ...')
    deliver(repo, branch, local, remote, {'result': 'published', 'commit': local, 'repo': repo, 'reconciled': True,
                                         'branch': branch, 'copied_at': _commit_time(repo, local)})


def readback(repo, commit, files=None):
    """A fresh clone at the exact commit, every LFS object fetched and its hash verified. With
    `files` (LFS pointer paths, OM Browser's), only those objects are fetched and verified."""
    tmp = pathlib.Path(tempfile.mkdtemp(prefix='readback-', dir=hp.PRESERVE))
    try:
        clone = _clone_without_readable(repo, tmp, 'c', commit, timeout=600)
        git(repo, clone, 'checkout', '-q', commit)
        if files is None:
            git(repo, clone, 'lfs', 'fetch', 'origin', commit, timeout=1800)
            pointers = {name: c['file'] for name, c in json.loads((clone / 'manifest.json').read_text())['components'].items()}
        else:
            git(repo, clone, 'lfs', 'fetch', 'origin', commit, '--include=' + ','.join(files), timeout=1800)
            pointers = {rel: rel for rel in files}
        for name, rel in pointers.items():
            m = POINTER.fullmatch((clone / rel).read_text())
            if not m:
                raise Refused('Read back: ' + rel + ' is not an LFS pointer.')
            obj = clone / '.git/lfs/objects' / m[1][:2] / m[1][2:4] / m[1]
            with open(obj, 'rb') as f:
                if hashlib.file_digest(f, 'sha256').hexdigest() != m[1]:
                    raise Refused('Read back: object for ' + name + ' does not match its pointer.')
    except Refused:
        raise
    except (OSError, ValueError, KeyError) as e:
        if isinstance(e, OSError) and e.errno in (errno.ENOSPC, errno.EDQUOT):
            raise
        raise Refused('Read back of ' + commit[:12] + ' failed (' + type(e).__name__ + '); the push is not reported as '
                      'a verified preservation.') from None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def record(row):
    hp.STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(hp.PRESERVATIONS, 'a') as f:
        f.write(json.dumps(dict(row, at=iso_now().isoformat())) + '\n')
    os.chmod(hp.PRESERVATIONS, 0o600)


# ---------- reading copy (branch `readable`, reading only; os#321) ----------

READABLE_WORK_ROOT = pathlib.Path('/run/om-hermes-readable')
READABLE_UNIT_EXPORT = '/tmp/om-hermes-readable-export'
READABLE_TOTAL_TIMEOUT = 180
READABLE_MIN_FREE_BYTES = 32 * 1024 * 1024


class _ReadableStopped(BaseException):
    """Raised on SIGTERM/SIGINT/SIGHUP so the reading copy always removes its working folder."""


@contextlib.contextmanager
def _cleanup_on_signal():
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    saved = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    for s in saved:
        signal.signal(s, lambda n, _f: (_ for _ in ()).throw(_ReadableStopped('signal ' + str(n))))
    try:
        yield
    finally:
        for s, prev in saved.items():
            signal.signal(s, prev)


def _remaining(deadline: float, cap: float = READABLE_TOTAL_TIMEOUT) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise Refused('the reading copy reached its time limit')
    return min(left, cap)


def cleanup_readable_leftovers(work_root: pathlib.Path):
    """Remove any leftover working folder or file under `work_root` before starting a new run."""
    for entry in list(work_root.iterdir()):
        if entry.is_symlink() or not entry.is_dir():
            entry.unlink(missing_ok=True)
        else:
            shutil.rmtree(entry, ignore_errors=True)


def check_readable_content(rel: str, data: bytes) -> bool:
    """Strict om_redact.sanitize check on path and exact UTF-8 bytes; any hit or error means not shown."""
    if not isinstance(rel, str) or not isinstance(data, (bytes, bytearray)):
        return False
    try:
        from om_redact import sanitize
        p_clean, p_hits = sanitize(rel)
        text = bytes(data).decode('utf-8')
        t_clean, t_hits = sanitize(text)
        return not p_hits and p_clean == rel and not t_hits and t_clean == text
    except Exception:  # noqa: BLE001 - fail closed: an error of the check means not shown
        return False


def readable_readme(shown: int, shipped: int, not_shown_check: int, backup_branch: str) -> bytes:
    """Counts-only summary for the reading branch: no timestamps, no omitted file names."""
    lines = ['# OM Hermes reading copy', '',
             'This branch holds a copy of OM Hermes notes for reading on GitHub only.',
             f'Restore never uses this branch; the encrypted backup lives on `{backup_branch}`.',
             "Deleted or newly held-back files disappear from the newest commit, while older versions stay in this branch's Git history.", '',
             f'- Shown: {shown} file(s)',
             f'- Not shown: {shipped + not_shown_check} file(s) total',
             f'  - Shipped files not shown: {shipped} file(s)',
             f'  - Not shown by the check: {not_shown_check} file(s)']
    return ('\n'.join(lines) + '\n').encode('utf-8')


def _readable_git(repo, cwd, *args, check=True, timeout=60, binary=False, input=None):
    if args and args[0] in REMOTE_COMMANDS:
        ensure_known_hosts()
    cfg = ('-c', 'core.hooksPath=/dev/null', '-c', 'core.autocrlf=false', '-c', 'core.safecrlf=false',
           '-c', 'user.name=OM Hermes preservation', '-c', f'user.email=om-hermes@{DEV_HOST}.invalid')
    try:
        p = subprocess.run(['git', *cfg, *args], check=False, text=not binary, timeout=timeout,
                           cwd=str(cwd) if cwd else None, env=git_env(), input=input,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except subprocess.TimeoutExpired:
        raise Refused('git ' + args[0] + ' timed out') from None
    if check and p.returncode:
        raise Refused('git ' + args[0] + ' failed (exit ' + str(p.returncode) + ')')
    return p


def _read_exported(export_dir: pathlib.Path, rel: str, limit: int) -> bytes | None:
    """Read one exported regular file owned by export_dir's uid without following any symlink."""
    parts = pathlib.PurePosixPath(rel).parts
    if not parts:
        return None
    flags, handles = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, []
    try:
        root_fd = os.open(export_dir, flags)
        handles.append(root_fd)
        uid = os.fstat(root_fd).st_uid
        cur = os.open('files', flags, dir_fd=root_fd)
        handles.append(cur)
        for part in parts[:-1]:
            cur = os.open(part, flags, dir_fd=cur)
            handles.append(cur)
        info = os.stat(parts[-1], dir_fd=cur, follow_symlinks=False)
        data, _problem = read_regular_file(cur, parts[-1], limit)
        if data is None or info.st_nlink != 1 or info.st_uid != uid:
            return None
        return data
    except OSError:
        return None
    finally:
        for fd in reversed(handles):
            os.close(fd)


def export_readable_as_hermes(export_dir: pathlib.Path, deadline: float) -> dict:
    import om_hermes_update as upd
    ids = upd.account()
    if ids is None:
        raise Refused('OM Hermes is not installed')
    export_dir.mkdir(mode=0o700, parents=True)
    os.chown(export_dir, *ids)
    # Bind export_dir into unit private /tmp: host /run/om-hermes-readable/<id> is 0700 root:root,
    # so binding onto itself would fail traversal with EACCES inside the om-hermes unit.
    try:
        rc, out, _ = upd.as_hermes(
            ['/usr/bin/python3', '-I', str(INSTALLED / 'bin/om-assist-state'), 'readable-export', READABLE_UNIT_EXPORT],
            extra=['BindPaths=' + str(export_dir) + ':' + READABLE_UNIT_EXPORT, 'PrivateNetwork=yes'],
            timeout=_remaining(deadline, 120), kind='snapshot')
    except ValueError:
        raise Refused('reading copy export timed out or failed') from None
    try:
        result = json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise Refused('reading copy export failed (exit ' + str(rc) + ')') from None
    if rc or not isinstance(result, dict) or result.get('error') or not isinstance(result.get('files'), list):
        raise Refused('reading copy export failed')
    return result


def prepare_readable_files(export_dir: pathlib.Path, exported: dict, backup_branch: str,
                           deadline: float | None = None) -> tuple[dict[str, tuple[bytes, bool]], dict]:
    """Validate exported files as root, drop shipped and checked-out files, and build README.md."""
    import om_hermes_state as state
    shipped = exported.get('shipped') if type(exported.get('shipped')) is int and exported['shipped'] >= 0 else 0
    not_shown_check = exported.get('skipped') if type(exported.get('skipped')) is int and exported['skipped'] >= 0 else 0
    files, seen, total = {}, set(), 0
    for row in exported.get('files', []):
        if deadline is not None:
            _remaining(deadline)
        rel = row.get('path') if isinstance(row, dict) else None
        if (not isinstance(rel, str) or rel in seen or rel == 'README.md'
                or not (rel == 'config.yaml.sanitized' or state.is_readable_path(rel))):
            not_shown_check += 1
            continue
        seen.add(rel)
        data = _read_exported(export_dir, rel, state.READABLE_FILE_LIMIT)
        if data is None:
            not_shown_check += 1
            continue
        if rel.startswith('skills/') and state.provenance(rel, hashlib.sha256(data).hexdigest()) is not None:
            shipped += 1
        elif total + len(data) > state.READABLE_TOTAL_LIMIT or not check_readable_content(rel, data):
            not_shown_check += 1
        else:
            total += len(data)
            files[rel] = (data, row.get('executable') is True)
    if deadline is not None:
        _remaining(deadline)
    readme = readable_readme(len(files), shipped, not_shown_check, backup_branch)
    if not check_readable_content('README.md', readme):
        raise Refused('the password check did not pass on the reading copy summary')
    files['README.md'] = (readme, False)
    return files, {'shown': len(files) - 1, 'shipped': shipped,
                   'not_shown_check': not_shown_check, 'not_shown': shipped + not_shown_check}


def _verify_readable_index(repo: str, repo_dir: pathlib.Path, files: dict[str, tuple[bytes, bool]], deadline: float):
    """Verify the Git index holds exactly `files` and re-check the exact blob bytes to be committed."""
    staged = {}
    for entry in _readable_git(repo, repo_dir, 'ls-files', '-s', '-z', timeout=_remaining(deadline), binary=True).stdout.split(b'\0'):
        if not entry:
            continue
        meta, sep, path_b = entry.partition(b'\t')
        parts = meta.decode('ascii', errors='replace').split() if sep else []
        try:
            path = path_b.decode('utf-8') if sep else ''
        except UnicodeDecodeError:
            raise Refused('unexpected Git index entry for the reading copy') from None
        if len(parts) != 3 or parts[2] != '0' or parts[0] not in ('100644', '100755') or path in staged:
            raise Refused('unexpected Git index entry for the reading copy')
        staged[path] = (parts[0], parts[1])
    if set(staged) != set(files):
        raise Refused('staged reading copy paths differ from checked files')
    for rel, (expected, executable) in files.items():
        mode, oid = staged[rel]
        blob = _readable_git(repo, repo_dir, 'cat-file', 'blob', oid, timeout=_remaining(deadline), binary=True).stdout
        if mode != ('100755' if executable else '100644') or blob != expected or not check_readable_content(rel, blob):
            raise Refused('staged content did not match the checked bytes')


def _require_private_for_readable(repo: str, deadline: float):
    budget = _remaining(deadline, 20)
    try:
        fn = getattr(private, 'side_effect', None)
        target = fn if callable(fn) else private
        params = inspect.signature(target).parameters.values()
        takes_timeout = any(p.name == 'timeout' or p.kind is inspect.Parameter.VAR_KEYWORD for p in params)
        ok = (private(repo, timeout=budget) if takes_timeout else private(repo)) is True
    except Exception as e:  # noqa: BLE001 - fail closed on any privacy check error
        raise Refused('could not confirm repository visibility is private') from e
    _remaining(deadline)
    if not ok:
        raise Refused('repository is not confirmed private by GitHub')


def publish_readable(repo: str, backup_branch: str, *, exporter=None, timeout: float = READABLE_TOTAL_TIMEOUT) -> dict:
    """Export, check and push the reading copy to branch `readable` from a memory-only folder under
    READABLE_WORK_ROOT. Always clears leftovers first and removes the whole run folder (with .git)."""
    if backup_branch == READABLE_BRANCH:
        raise Refused('branch must not be "' + READABLE_BRANCH + '"; that branch is reserved for the reading copy.')
    deadline = time.monotonic() + timeout
    work_root = preserve_root_dir(READABLE_WORK_ROOT, refused_cls=Refused)
    cleanup_readable_leftovers(work_root)
    fs = os.statvfs(work_root)
    if fs.f_bavail * fs.f_frsize < READABLE_MIN_FREE_BYTES:
        raise Refused('not enough free memory space under ' + str(work_root))
    run_dir = None
    with _cleanup_on_signal():
        try:
            run_dir = work_root / uuid.uuid4().hex[:12]
            run_dir.mkdir(mode=0o700)
            export_dir, repo_dir = run_dir / 'export', run_dir / 'work'
            exported = (exporter or export_readable_as_hermes)(export_dir, deadline)
            files, counts = prepare_readable_files(export_dir, exported, backup_branch, deadline=deadline)
            shutil.rmtree(export_dir, ignore_errors=True)
            _require_private_for_readable(repo, deadline)
            repo_dir.mkdir(mode=0o700)
            _readable_git(repo, repo_dir, 'init', '-q', '-b', READABLE_BRANCH, timeout=_remaining(deadline))
            _readable_git(repo, repo_dir, 'remote', 'add', 'origin', remote_url(repo), timeout=_remaining(deadline))
            ls = _readable_git(repo, None, 'ls-remote', remote_url(repo), 'refs/heads/' + READABLE_BRANCH,
                               timeout=_remaining(deadline, 60))
            head = ls.stdout.strip().split('\t')[0] if ls.stdout.strip() else ''
            head = head if re.fullmatch(r'[0-9a-f]{40}', head) else None
            if head:
                ref = 'refs/remotes/origin/' + READABLE_BRANCH
                _readable_git(repo, repo_dir, 'fetch', '-q', '--depth=1', 'origin',
                              'refs/heads/' + READABLE_BRANCH + ':' + ref, timeout=_remaining(deadline))
                head = _readable_git(repo, repo_dir, 'rev-parse', ref, timeout=_remaining(deadline)).stdout.strip()
                _readable_git(repo, repo_dir, 'checkout', '-q', '-B', READABLE_BRANCH, head, timeout=_remaining(deadline))
                _readable_git(repo, repo_dir, 'rm', '-rfq', '--ignore-unmatch', '.', timeout=_remaining(deadline))
            for rel, (data, executable) in sorted(files.items()):
                dest = repo_dir / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
                os.chmod(dest, 0o755 if executable else 0o644)
            _readable_git(repo, repo_dir, 'add', '-f', '-A', timeout=_remaining(deadline))
            _verify_readable_index(repo, repo_dir, files, deadline)
            if head and _readable_git(repo, repo_dir, 'diff', '--cached', '--quiet',
                                      check=False, timeout=_remaining(deadline)).returncode == 0:
                return dict(counts, result='no-change', branch=READABLE_BRANCH, commit=head)
            msg = (f"Update OM Hermes reading copy {iso_now().strftime('%Y-%m-%d %H:%M UTC')}\n\n"
                   f"Shown: {counts['shown']} file(s). Shipped not shown: {counts['shipped']} file(s). "
                   f"Not shown by the check: {counts['not_shown_check']} file(s).\n"
                   + READABLE_COMMIT_MARKER + '\n')
            _readable_git(repo, repo_dir, 'commit', '-q', '-F', '-', input=msg, timeout=_remaining(deadline))
            commit = _readable_git(repo, repo_dir, 'rev-parse', 'HEAD', timeout=_remaining(deadline)).stdout.strip()
            _require_private_for_readable(repo, deadline)
            _readable_git(repo, repo_dir, 'push', 'origin', commit + ':refs/heads/' + READABLE_BRANCH,
                          timeout=_remaining(deadline))
            return dict(counts, result='published', branch=READABLE_BRANCH, commit=commit)
        finally:
            if run_dir is not None:
                shutil.rmtree(run_dir, ignore_errors=True)


def update_readable_copy(settings, *, exporter=None, timeout: float = READABLE_TOTAL_TIMEOUT) -> dict | None:
    """Run the reading copy after a finished backup; warn on any fault and never raise."""
    if settings.get('branch') == READABLE_BRANCH:
        echo('  ! Reading copy skipped: branch must not be "' + READABLE_BRANCH + '".')
        return None
    try:
        hp.PRESERVE.mkdir(mode=0o700, exist_ok=True)
        fd = os.open(hp.PRESERVE / 'readable.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError as e:
        echo('  ! Reading copy not published (' + type(e).__name__ + '); the encrypted backup is complete.')
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            echo('  ! Reading copy already running; skipped. The encrypted backup is complete.')
            return None
        res = publish_readable(settings['state_repo'], settings['branch'], exporter=exporter, timeout=timeout)
        suffix = ' (unchanged)' if res['result'] == 'no-change' else ''
        echo(f"  Reading copy ({READABLE_BRANCH}): {res['shown']} shown, {res['shipped']} shipped not shown, "
             f"{res['not_shown_check']} not shown by the check{suffix}.")
        return res
    except _ReadableStopped:
        echo('  ! Reading copy stopped by signal; the encrypted backup is complete.')
        return None
    except (Refused, OSError, ValueError) as e:
        reason = str(e) if isinstance(e, Refused) else type(e).__name__
        echo('  ! Reading copy not published (' + reason + '); the encrypted backup is complete.')
        return None
    finally:
        os.close(fd)


# ---------- restore ----------

NO_STATE = 'No preserved OM Hermes state exists yet.'
#: How far back along the branch recover looks for the newest valid preservation.
LOOKBACK = 200


def manifest_problem(manifest) -> str | None:
    """Why a parsed manifest.json is not a version 3 preservation that preserve apply writes, or None."""
    if not isinstance(manifest, dict):
        return 'manifest.json is not an object'
    version = manifest.get('schema_version')
    if version != 3:
        # Older preservations stay in the branch's history; recover walks past them like any other
        # unusable commit. Only a newer version stops it (a newer OS wrote it).
        newer = not (type(version) is int and version < 3)
        return ('unknown' if newer else 'older') + ' schema_version ' + repr(version)[:20]
    import om_hermes_state as state
    return state.copy_problem(manifest)


def _tree_entry(repo, clone, commit, path):
    """(mode, type) of a path in a commit's tree, or None when it is absent. Trees are local even
    in a blob-less clone, so this never depends on the network."""
    p = git(repo, clone, 'ls-tree', commit, '--', path, check=False, timeout=120)
    if p.returncode:
        raise Refused('Could not read the tree of ' + commit[:12] + ': ' + (p.stderr or p.stdout).strip()[-200:])
    fields = p.stdout.split(None, 3)
    return (fields[0], fields[1]) if len(fields) >= 3 else None


def _blob(repo, clone, commit, path) -> str:
    """A file's content. In a blob-less clone this fetches it, so a failure is a failed read,
    never evidence that the commit is not a preservation."""
    p = git(repo, clone, 'show', commit + ':' + path, check=False, timeout=120)
    if p.returncode:
        raise Refused('Could not read ' + path + ' of ' + commit[:12] + ' (' + (p.stderr or p.stdout).strip()[-200:]
                      + '); nothing was skipped or restored. Try again.')
    return p.stdout


def preservation_problem(repo, clone, commit) -> str | None:
    """Why a commit is not an OM Hermes preservation, read from its tree alone, or None. Raises
    Refused when a file that is there cannot be read."""
    for path in ('manifest.json', '.gitattributes'):
        entry = _tree_entry(repo, clone, commit, path)
        if entry is None:
            return 'it has no ' + path
        if entry != ('100644', 'blob'):
            return path + ' is not a regular file'
    text = _blob(repo, clone, commit, 'manifest.json')      # a failed read raises; it is never "not JSON"
    try:
        why = manifest_problem(json.loads(text))
    except json.JSONDecodeError:
        why = 'manifest.json is not JSON'
    if why:
        return why
    if _blob(repo, clone, commit, '.gitattributes') != LFS_PATTERN:
        return 'its .gitattributes is not the preservation pattern'
    return None


def latest_preservation(repo, branch):
    """(commit, committed_at, skipped) for the newest valid preservation on the branch, or None.

    Policy: the newest commit along the branch's first-parent history whose tree is a valid
    preservation. Owner commits on top of one (a README edit) keep its tree and so stay valid; a
    newer commit that is not a preservation is named in `skipped` with the reason, never restored.
    A branch that does not exist, or has no preservation at all (the repository's own initial
    commit), gives None. Only a temporary memory-only blob-less clone is made, and removed again."""
    if branch == READABLE_BRANCH:
        raise Refused('branch must not be "' + READABLE_BRANCH + '"; that branch is reserved for the reading copy.')
    if remote_head(repo, branch) is None:
        return None
    base = pathlib.Path(tempfile.mkdtemp(prefix='lookup-', dir=_memory_scratch_root()))
    try:
        git(repo, base, 'clone', '-q', '--bare', '--no-tags', '--filter=blob:none', '--single-branch', '--branch', branch,
            remote_url(repo), 'c', timeout=600)
        clone = base / 'c'
        commits = git(repo, clone, 'rev-list', '--first-parent', '--max-count=' + str(LOOKBACK), branch).stdout.split()
        skipped = []
        for commit in commits:
            why = preservation_problem(repo, clone, commit)
            if why and why.startswith('unknown schema_version'):
                # A newer CE wrote it: walking past it would restore older state in its place.
                raise Refused(commit[:12] + ' was written by a newer OS release (' + why + '); update OS, then '
                              'recover again. Nothing was changed.')
            if why is None:
                when = git(repo, clone, 'log', '-1', '--format=%cI', commit).stdout.strip()
                return commit, when, skipped
            skipped.append((commit, why))
        return None
    finally:
        shutil.rmtree(base, ignore_errors=True)


def fetch_revision(repo, revision, check=None, lfs=True) -> pathlib.Path:
    """A fresh clone at the exact commit, no local cache reused, with every LFS object unless `lfs` is
    false (an import brings its own components). `check`, when given, runs on the checked-out clone
    before any LFS object is fetched. Nothing of it is left behind on a failure."""
    base = hp.PRESERVE / 'restore' / uuid.uuid4().hex[:12]
    base.mkdir(parents=True, mode=0o755)
    try:
        ensure_known_hosts()
        clone = _clone_without_readable(repo, base, 'c', revision, timeout=600)
        git(repo, clone, 'checkout', '-q', revision)
        if git(repo, clone, 'rev-parse', 'HEAD').stdout.strip() != revision:
            raise Refused('The clone is not at ' + revision + '.')
        if check:
            check(clone)
        if lfs:
            git(repo, clone, 'lfs', 'fetch', 'origin', revision, timeout=1800)
            git(repo, clone, 'lfs', 'checkout', timeout=600)
        for p in [base, *base.rglob('*')]:
            if not p.is_symlink():
                os.chmod(p, 0o755 if p.is_dir() else 0o644)
    except BaseException:
        shutil.rmtree(base, ignore_errors=True)
        raise
    return clone


def describe(repo, clone, revision, title) -> str:
    """The revision's header lines for a preview; returns when it was preserved."""
    manifest = json.loads((clone / 'manifest.json').read_text())
    when = git(repo, clone, 'log', '-1', '--format=%cI', revision).stdout.strip()
    echo(title + ': ' + revision[:12] + ' (preserved ' + local_time(when) + ')')
    echo('  Components           ' + ', '.join(sorted(manifest['components'])))
    return when


def import_steps(revision='COMMIT', *, repo=None) -> str:
    return ('The recovery identity never comes to this machine (#62 §0.7). Decrypt on your workstation and import here:\n'
            '  1. sudo omctl host hermes restore --import-prepare     (a transport key; prints its recipient)\n'
            '  2. On your workstation: pwsh -NoProfile -File .\\machines\\windows\\Export-HermesRestore.ps1 -Revision ' + revision
            + ' -Recipient <that recipient> -Identity <your recovery identity file> -Out <folder>'
            + hp.restore_repository_option(repo)
            + '  3. Copy <folder> here, then preview (keeps key) or apply to scratch (consumes key): '
            'sudo omctl host hermes restore --import <folder> --target scratch [apply]\n'
            '  4. To replace live Hermes directly (or after a fresh step 1 + 2 if scratch apply consumed the key): '
            'sudo omctl host hermes restore --import <folder> --target live apply (RESTORE-HERMES). '
            'To go back afterwards: sudo omctl host hermes restore --rollback apply.')


def restore_main(revision, do_apply) -> int:
    """`restore COMMIT`: the revision, fetched fresh and checked, and the way to restore it. Nothing
    here decrypts: the private identity stays in the owner's custody (#62 §0.7), so the owner
    decrypts on your workstation and `restore --import` brings the result in."""
    if not re.fullmatch(r'[0-9a-f]{40}', revision or ''):
        raise Refused('REVISION must be a full 40-character commit id of the state repository.')
    settings = preserve_state_settings(refused_cls=Refused)
    if not hp.DEPLOY_KEY.is_file():
        raise Refused('No preservation deploy key on this machine; see docs/agents/HERMES.md, "Preservation".')

    def shape(clone):
        why = preservation_problem(settings['state_repo'], clone, revision)
        if why:
            raise Refused(revision[:12] + ' is not an OM Hermes preservation (' + why + '); nothing was changed.')
    clone = fetch_revision(settings['state_repo'], revision, check=shape, lfs=False)
    try:
        describe(settings['state_repo'], clone, revision, 'OM Hermes RESTORE PREVIEW')
    finally:
        shutil.rmtree(clone.parent, ignore_errors=True)
    if do_apply:
        raise Refused('restore apply needs the owner-side export; nothing was changed.\n' + import_steps(revision, repo=settings['state_repo']))
    echo('\n' + import_steps(revision, repo=settings['state_repo']) + '\n\nNo changes made.')
    return 0


# ---------- the owner-side export, imported (#62 §0.7) ----------

#: How long a transport key may wait for its export; an older one is destroyed, never used.
TRANSPORT_TTL = 24 * 3600
EXPORT = 'EXPORT.json'
EXPORT_KIND = 'ce-hermes-restore-export'
COMPONENT_FILE = re.compile(r'payload/[A-Za-z0-9._-]+\.tar\.zst\.age\Z')


def transport_dir() -> pathlib.Path:
    """Root-only: the ephemeral transport key and its record."""
    return hp.STATE / 'import'


def destroy_transport() -> bool:
    return preserve_destroy_transport(transport_dir())


def import_prepare(revision=None, *, repo=None) -> int:
    """`restore --import-prepare`: an ephemeral age key for one owner-side export. Root-only on this
    machine, never printed, replacing any earlier one; only its public recipient is shown. It decrypts
    nothing but what the owner re-encrypts to it, and is destroyed by the import that uses it or
    when it expires."""
    if not repo:
        repo = preserve_state_settings(refused_cls=Refused)['state_repo']
    folder = transport_dir()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    st_ = os.lstat(folder)
    if stat.S_ISLNK(st_.st_mode) or not stat.S_ISDIR(st_.st_mode) or st_.st_uid != os.geteuid():
        raise Refused(str(folder) + ' is not a folder owned by this account; nothing was created.')
    os.chmod(folder, 0o700)
    if destroy_transport():
        echo('Destroyed the earlier transport key.')
    key = run(hp.classic_age_keygen(), stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout
    path = folder / 'transport.key'
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(key)
    key = None
    recipient = run(['age-keygen', '-y', str(path)], stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.strip()
    if not hp.AGE_RECIPIENT.fullmatch(recipient):
        destroy_transport()
        raise Refused('age-keygen did not give a usable recipient; nothing was kept.')
    atomic(folder / 'transport.json', json.dumps({'schema': 1, 'recipient': recipient, 'created': int(time.time())}) + '\n',
           0o600)
    echo('Prepared a transport key for one import (root-only in ' + str(folder) + ', valid '
         + str(TRANSPORT_TTL // 3600) + ' h). Its recipient:\n\n  ' + recipient + '\n\n'
         'On your workstation, with your recovery identity:\n  pwsh -NoProfile -File .\\machines\\windows\\Export-HermesRestore.ps1 -Revision '
         + (revision or 'COMMIT') + ' -Recipient ' + recipient + ' -Identity <your recovery identity file> -Out <folder>'
         + hp.restore_repository_option(repo) + 'It prints a SHA-256; copy <folder> here, then:\n'
         '  sudo omctl host hermes restore --import <folder> --target scratch apply')
    return 0


def transport() -> dict:
    """The prepared transport key, or a refusal that says how to make one. An expired or unreadable
    key is destroyed, never used."""
    return preserve_read_transport(
        transport_dir(), read_bytes=lambda p: read_regular(p, limit=4096), destroy=destroy_transport,
        prepare_cmd='sudo omctl host hermes restore --import-prepare', action_phrase='export',
        ttl=TRANSPORT_TTL, refused_cls=Refused, return_identity=True,
    )


def read_export(folder: pathlib.Path) -> tuple[dict, str]:
    """EXPORT.json of an owner-side export, read without following a link, and its SHA-256, which
    the owner compares with what Export-HermesRestore.ps1 printed on your workstation."""
    try:
        st_ = os.lstat(folder)
    except FileNotFoundError:
        raise Refused('No export folder at ' + str(folder) + '.') from None
    if stat.S_ISLNK(st_.st_mode) or not stat.S_ISDIR(st_.st_mode):
        raise Refused(str(folder) + ' is not a folder (a link is never followed).')
    try:
        data = read_regular(folder / EXPORT, limit=1024**2)
        doc = json.loads(data)
    except FileNotFoundError:
        raise Refused(str(folder) + ' holds no ' + EXPORT + '; it is not an export from Export-HermesRestore.ps1.') from None
    except Refused:
        raise
    except OSError as e:
        raise Refused(str(folder / EXPORT) + ' cannot be read (' + type(e).__name__ + '; a link is never followed).') from None
    except ValueError:
        raise Refused(str(folder / EXPORT) + ' is not JSON.') from None
    files = doc.get('files') if isinstance(doc, dict) else None
    if (not isinstance(doc, dict) or doc.get('kind') != EXPORT_KIND or doc.get('schema') != 1
            or not re.fullmatch(r'[0-9a-f]{40}', str(doc.get('revision'))) or not hp.STATE_REPO.fullmatch(str(doc.get('repo')))
            or not hp.AGE_RECIPIENT.fullmatch(str(doc.get('recipient')))
            or not re.fullmatch(r'[0-9a-f]{64}', str(doc.get('manifest_sha256'))) or not isinstance(files, dict) or not files
            or not all(COMPONENT_FILE.match(str(rel)) and isinstance(meta, dict)
                       and re.fullmatch(r'[0-9a-f]{64}', str(meta.get('sha256'))) and type(meta.get('bytes')) is int
                       and meta['bytes'] >= 0 for rel, meta in files.items())):
        raise Refused(str(folder / EXPORT) + ' is not an export Export-HermesRestore.ps1 writes; nothing was imported.')
    return doc, hashlib.sha256(data).hexdigest()


def stage_import(folder: pathlib.Path, doc: dict, clone: pathlib.Path, manifest: dict):
    """Each re-encrypted component, copied from the owner's folder into the root-only clone in place
    of its LFS pointer, at the digest and size EXPORT.json records. The copy is what is checked and
    used, so the folder changing afterwards changes nothing."""
    want = sorted(c['file'] for c in manifest['components'].values())
    if sorted(doc['files']) != want:
        missing = len(set(want) - set(doc['files']))
        extra = len(set(doc['files']) - set(want))
        raise Refused('The export does not hold exactly the components the revision names ('
                      + str(missing) + ' missing, ' + str(extra) + ' unexpected); nothing was imported.')
    for rel in want:
        meta, dest = doc['files'][rel], clone / rel
        try:
            fd = os.open(folder / rel, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError as e:
            raise Refused(rel + ' of the export cannot be read (' + type(e).__name__ + '); nothing was imported.') from None
        tmp = dest.with_name('.' + dest.name + '.import')
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise Refused(rel + ' of the export is not a regular file; nothing was imported.')
            h, size = hashlib.sha256(), 0
            with os.fdopen(fd, 'rb', closefd=False) as f, open(tmp, 'wb') as out:
                for chunk in iter(lambda: f.read(1 << 20), b''):
                    size += len(chunk)
                    if size > meta['bytes']:
                        break
                    h.update(chunk)
                    out.write(chunk)
            if size != meta['bytes'] or h.hexdigest() != meta['sha256']:
                raise Refused(rel + ' is not the file the export recorded; nothing was imported.')
            os.chmod(tmp, 0o644)
            os.replace(tmp, dest)
        finally:
            os.close(fd)
            with contextlib.suppress(FileNotFoundError):
                tmp.unlink()


#: Marks a scratch import of version 3: the only plain copy there is until it is put in place.
KEPT = 'KEEP-UNTIL-IN-PLACE'


def scratch_root() -> pathlib.Path:
    return hp.PRESERVE / 'scratch'


def isolated(clone, base=None) -> tuple[list, dict]:
    """(props, env) of a state unit that sees the clone read-only, `base` read-write when given, never
    the live Hermes home, and no network."""
    props = hp.hardening() + ['BindReadOnlyPaths=' + str(clone), 'PrivateNetwork=yes']
    env = {'LANG': 'C.UTF-8', 'PATH': '/usr/bin', 'USER': hp.USER, 'LOGNAME': hp.USER, 'HOME': '/tmp'}
    if base is not None:
        props.append('BindPaths=' + str(base))
        env.update(HOME=str(base), OM_HERMES_SOURCE=str(base / 'home'))
    return props, env


def state_json(rc, out, err) -> dict:
    try:
        result = json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {'error': 'the state program gave no answer (exit code ' + str(rc) + ')'}
    if result.get('names'):
        result['error'] = str(result.get('error')) + ' (' + unreadable(result['names']) + ')'
    return result


def probe_summary(probe) -> str:
    return (str(probe['found']) + ' of ' + str(len(probe['probed'])) + ' sampled messages found by search ('
            + str(probe['searchable']) + ' searchable of ' + str(probe['messages']) + '); ' + str(probe['sessions'])
            + ' sessions, ' + str(probe['children']) + ' with a parent, lineage intact (depth ' + str(probe['max_depth']) + ')'
            + ('; index rebuilt in a scratch copy, as Hermes does at its next start' if probe.get('index') == 'rebuilt' else ''))


NO_SEARCH = 'the check of the old sessions did not pass; every message is kept. This is a case for the OS lead'


def copy_lines(result) -> list[str]:
    """What a version 3 copy proved, read back in its new folder: counts only."""
    jobs = result.get('jobs')
    waiting = result.get('waiting')
    jobs_txt = 'unknown' if jobs is None else str(jobs)
    wait_txt = 'unknown' if waiting is None else str(waiting)
    kept = int(result.get('kept') or 0)
    inert_line = ('  Kept as data only    ' + str(kept) + ' store(s) archived: ' + jobs_txt + ' job(s), '
                  + wait_txt + ' waiting message(s); none of them runs' if kept else
                  '  Kept as data only    0 job(s), 0 waiting message(s); none of them runs')
    lines = ['  Read back            ' + str(result['files']) + ' files, ' + str(result['links']) + ' links and '
             + str(result['databases']) + ' databases, exactly as backed up',
             '  Search and lineage   ' + (probe_summary(result['probe']) if result['probe'] else NO_SEARCH if result['probe'] is False
                                         else 'no session database in this copy'),
             inert_line]
    if 'credentials_preserved' in result:
        lines.append('  Logins & pairings    ' + str(result['credentials_preserved']) + ' file(s) preserved (never printed)')
    return lines


def restore_import(folder, target, do_apply, revision=None) -> int:
    """`restore --import DIR --target scratch|live`: a version 3 revision the owner decrypted on a
    workstation and re-encrypted to this machine's transport key. Root fetches the revision fresh
    and proves every component matches the manifest. `scratch` writes an isolated copy; `live` runs
    all preflight checks first, stages and verifies a complete copy beside the live Hermes, swaps
    atomically while keeping the previous Hermes intact beside it, and pauses Hermes."""
    import om_hermes_update as upd
    if target not in ('scratch', 'live'):
        raise Refused('--target is scratch (an isolated scratch home) or live (replaces the live state).')
    settings = preserve_state_settings(refused_cls=Refused)
    repo = settings['state_repo']
    if upd.account() is None:
        raise Refused('OM Hermes is not installed; nothing to import into.')
    if not hp.DEPLOY_KEY.is_file():
        raise Refused('No preservation deploy key on this machine: run sudo omctl host hermes recover apply first.')
    if target == 'live':
        if upd.chats():
            raise Refused('A Hermes chat is open; end it before restoring.')
        _require_no_unfinished_live_restore()
        _run_live_preflight(0)
    for old in scratch_root().glob('*/' + KEPT) if do_apply and target == 'scratch' else ():
        raise Refused('The copy restored last is still in ' + str(old.parent) + ' and may be needed. When it is in place or '
                      'no longer wanted: sudo rm -r ' + str(old.parent) + '. Nothing was imported.')
    key = transport()
    folder = pathlib.Path(folder)
    doc, digest = read_export(folder)
    if revision and revision != doc['revision']:
        raise Refused('The export is of ' + doc['revision'][:12] + ', not ' + str(revision)[:12] + '; nothing was imported.')
    revision = doc['revision']
    if doc['recipient'] != key['recipient']:
        raise Refused('The export was made for another transport recipient (' + doc['recipient'][:12] + '…) than the one '
                      'prepared here (' + key['recipient'][:12] + '…); export again with the recipient --import-prepare '
                      'printed. Nothing was imported.')
    if doc['repo'] != repo:
        raise Refused('The export is of ' + doc['repo'] + ', not ' + repo + '; nothing was imported.')

    def shape(clone):
        why = preservation_problem(repo, clone, revision)
        if why:
            raise Refused(revision[:12] + ' is not an OM Hermes preservation (' + why + '); nothing was imported.')
        if hashlib.sha256((clone / 'manifest.json').read_bytes()).hexdigest() != doc['manifest_sha256']:
            raise Refused('The export was made from another manifest than ' + revision[:12] + ' holds; nothing was imported.')
    clone, used = fetch_revision(repo, revision, check=shape, lfs=False), False
    try:
        manifest = json.loads((clone / 'manifest.json').read_text())
        stage_import(folder, doc, clone, manifest)
        when = describe(repo, clone, revision, 'OM Hermes IMPORT ' + ('' if do_apply else 'PREVIEW ') + 'into the '
                        + ('isolated scratch home' if target == 'scratch' else 'LIVE home'))
        echo('  Export SHA-256       ' + digest + ' (compare with what Export-HermesRestore.ps1 printed)')
        props, env = isolated(clone)
        used = True
        rc, out, err = upd.as_hermes(['/usr/bin/python3', '-I', str(INSTALLED / 'bin/om-assist-state'),
                                      'restore-copy', *(['--live-check'] if target == 'live' else []), str(clone)],
                                     props=props, env=env, stdin=key['identity'] + '\n', timeout=1800)
        check = state_json(rc, out, err)
        if rc or check.get('error'):
            raise Refused('The export did not decrypt and validate: ' + str(check.get('error'))[:300] + '. Nothing was '
                          'imported.')
        echo('✓ Decrypted with the transport key and validated privately: ' + ', '.join(sorted(manifest['components'])))
        for line in copy_lines(check):
            echo(line)
        if target == 'live':
            pre = _run_live_preflight(int(check.get('bytes') or 0))
            echo('  Local state now      '
                 + (str(pre['live_bytes'] // 1024**2) + ' MiB (' + str(pre['credentials'])
                    + ' login/pairing file(s) will be preserved)' if pre['exists'] else 'absent (rebuilt server)')
                 + '; applying replaces it, including anything newer than ' + local_time(when) + '.')
        if not do_apply:
            echo('\nNo changes made. The transport key stays until an import apply uses it or it expires. Apply with: '
                 'sudo omctl host hermes restore --import ' + str(folder) + ' --target ' + target + ' apply')
            return 0
        if target == 'scratch':
            return import_scratch(clone, key['identity'], revision)
        from om_manage import confirm
        confirm('Replace live OM Hermes state with ' + revision[:12] + ' from export ' + digest[:12] + '…? The previous '
                'Hermes stays complete beside it until you remove it or run another restore; logins and pairings stay.',
                'RESTORE-HERMES')
        return live_restore_apply(clone, key['identity'], revision, digest, check)
    finally:
        key = None
        shutil.rmtree(clone.parent, ignore_errors=True)
        if do_apply and used:
            destroy_transport()
            echo('Destroyed the transport key: a further import needs --import-prepare and a new export.')


def import_scratch(clone, identity, revision) -> int:
    """The import applied to an isolated scratch home in a unit that sees only the clone and the
    scratch folder: never the live home, no network, Hermes untouched."""
    import om_hermes_update as upd
    root = scratch_root()
    if root.is_symlink():
        raise Refused(str(root) + ' is a link; inspect it. Nothing was imported.')
    for old in sorted(root.iterdir()) if root.is_dir() else []:
        if (old / KEPT).exists():
            raise Refused('A restored copy is still in ' + str(old) + '. Nothing was imported.')
        shutil.rmtree(old)
        echo('Removed the earlier scratch import ' + str(old) + '.')
    base = root / uuid.uuid4().hex[:12]
    base.mkdir(parents=True, mode=0o700)
    os.chown(base, *upd.account())
    (base / KEPT).touch(mode=0o600)
    props, env = isolated(clone, base)
    rc, out, err = upd.as_hermes(['/usr/bin/python3', '-I', str(INSTALLED / 'bin/om-assist-state'),
                                  'restore-copy', str(clone), str(base / 'home')], props=props, env=env,
                                 stdin=identity + '\n', timeout=1800)
    result = state_json(rc, out, err)
    if rc or result.get('error'):
        (base / KEPT).unlink(missing_ok=True)           # a failed copy is no copy to keep
        with contextlib.suppress(OSError):
            record({'kind': 'import', 'target': 'scratch', 'result': 'failed', 'commit': revision, 'home': str(base / 'home')})
        raise Refused('The import into the scratch home failed: ' + str(result.get('error'))[:300] + '. What it reached '
                      'is kept in ' + str(base) + '; the live home and Hermes were not touched.')
    record({'kind': 'import', 'target': 'scratch', 'result': 'imported', 'commit': revision, 'home': str(base / 'home'),
            'jobs_inert': result.get('jobs'), 'probe': bool(result.get('probe'))})
    echo('✓ Imported ' + revision[:12] + ' into the scratch home ' + str(base / 'home') + '.')
    echo('\n'.join([*copy_lines(result),
                    'The live home and Hermes were not touched. Applying to scratch consumed the transport key; '
                    'to restore into live Hermes, run --import-prepare and export again, then: '
                    'sudo omctl host hermes restore --import <new-folder> --target live apply']))
    return 0


def restore_options(ap):
    """The restore options, for om_hermes.parser."""
    ap.add_argument('--import-prepare', action='store_true', dest='import_prepare')
    ap.add_argument('--import', dest='import_dir', metavar='DIR')
    ap.add_argument('--target', choices=('scratch', 'live'))
    ap.add_argument('--continue', action='store_true', dest='restore_continue')
    ap.add_argument('--rollback', action='store_true', dest='restore_rollback')
    return ap


def restore_dispatch(a, do_apply) -> int:
    """`host hermes restore`, by its options: --import-prepare; --import DIR --target scratch|live;
    --continue; --rollback; or a REVISION alone, which previews and says how to import."""
    cont = getattr(a, 'restore_continue', False)
    rb = getattr(a, 'restore_rollback', False)
    if cont or rb:
        if cont and rb:
            raise Refused('Choose either --continue or --rollback, not both.')
        if a.import_prepare or a.import_dir or a.target or a.revision:
            raise Refused(('--continue' if cont else '--rollback') + ' takes no REVISION, --import-prepare, --import or --target.')
        return restore_continue(do_apply) if cont else restore_rollback(do_apply)
    if a.import_prepare:
        if a.import_dir or a.target or a.revision:
            raise Refused('--import-prepare takes no REVISION, --import or --target.')
        return import_prepare()
    if a.import_dir:
        if not a.target:
            raise Refused('--import needs --target scratch (an isolated scratch home) or --target live (replaces the '
                          'live state).')
        import om_hermes_update as upd
        # One scratch import at a time: a second one must see the copy the first has restored.
        with upd.management() if do_apply and a.target == 'scratch' else contextlib.nullcontext():
            return restore_import(a.import_dir, a.target, do_apply, a.revision)
    if a.target:
        raise Refused('--target belongs to --import DIR.')
    if not a.revision:
        raise Refused('restore needs the REVISION to restore: a full commit id of the state repository.')
    return restore_main(a.revision, do_apply)


def recover_main(do_apply) -> int:
    """A fresh machine back to its last preserved OM Hermes state.

    A new machine has no deploy key, so `restore` refuses, and the key used to appear only as a
    side effect of `preserve apply`. This creates the key if it is missing and prints the steps
    the owner takes on GitHub (add it; remove the old machine's), then finds the latest preserved
    revision. With apply it prepares the transport key and prints the workstation export for that revision;
    the import that follows is the ordinary `restore --import`. Credentials and pairing are never
    preserved and are redone afterwards."""
    import om_hermes_update as upd
    settings = preserve_state_settings(refused_cls=Refused)
    repo = settings['state_repo']
    if upd.account() is None:
        raise Refused('The om-hermes account does not exist yet: run the foundation on ' + DEV_HOST + ' (or sudo omctl host update '
                      'apply), then sudo omctl host hermes start apply, then recover.')
    old_keys = ('The old machine\'s key can still write to ' + repo + '. List the keys (this machine\'s is titled with '
                'today\'s date) and remove the old one from an owner shell:\n'
                '  gh repo deploy-key list --repo ' + repo + '\n  gh repo deploy-key delete KEY_ID --repo ' + repo)
    if not hp.DEPLOY_KEY.is_file():
        if not do_apply:
            echo('RECOVER PLAN: no preservation deploy key on this machine. With apply, this creates one ('
                 + str(hp.DEPLOY_KEY) + ', root-only) and prints the command that adds it to ' + repo + '.\n\n'
                 + old_keys + '\n\nNo changes made.')
            return 1
        create_deploy_key(settings, rerun='sudo omctl host hermes recover apply')
        echo('\n' + old_keys)
        return 1
    branch = settings['branch']
    try:
        found = latest_preservation(repo, branch)
    except Refused as e:
        raise Refused(str(e) + ' Has the deploy key been added? gh repo deploy-key list --repo ' + repo) from e
    if found is None:
        echo(NO_STATE + ' ' + repo + ' (' + branch + ') holds no commit written by preserve apply. Nothing was '
             'changed; preserve first with sudo omctl host hermes preserve apply.')
        return 1
    commit, when, skipped = found
    for newer, why in skipped:
        echo('Skipping the newer commit ' + newer[:12] + ': not an OM Hermes preservation (' + why + ').')
    echo('Latest preserved revision of ' + repo + ': ' + commit + ' (preserved ' + local_time(when) + ')')
    if not do_apply:
        echo('No changes made. sudo omctl host hermes recover apply prepares the transport key (step 1) and prints '
             'the workstation export for this revision.\n' + import_steps(commit, repo=repo))
        return 0
    return import_prepare(commit, repo=repo)


RUNNING = ('active',)
INACTIVE = ('inactive', 'dead', 'failed')
ENABLED_STATES = ('enabled', 'disabled', 'static', 'indirect', 'masked', 'not-found')
LIVE_STAGE_RE = re.compile(r'\.hermes-restore-stage-[0-9a-f]{12}\Z')
LIVE_PREV_RE = re.compile(r'\.hermes-restore-previous-[0-9a-f]{12}\Z')
LIVE_RESTORE_MARGIN = 32 * 1024 * 1024
ROLLBACK_STAGES = ('rolling_back', 'rollback_stopped', 'rollback_parked_new', 'rollback_swapped')
LIVE_STAGES = ('staged', 'stopped', 'parked_old', 'swapped', 'paused', 'done', *ROLLBACK_STAGES, 'rolled_back')


def live_restore_state_path() -> pathlib.Path:
    return hp.STATE / 'live-restore.json'


def _validated_home_child(raw: str, pattern: re.Pattern[str]) -> pathlib.Path:
    p = pathlib.Path(raw)
    if p.parent != hp.HOME or not pattern.fullmatch(p.name):
        raise Refused('The live-restore state file names an unexpected path; inspect ' + str(live_restore_state_path()) + '.')
    if os.path.lexists(p) and p.is_symlink():
        raise Refused('A live-restore path is a symlink; inspect ' + str(hp.HOME) + '.')
    return p


def _read_live_state() -> dict | None:
    path = live_restore_state_path()
    try:
        raw = path.read_text(encoding='utf-8')
    except FileNotFoundError:
        return None
    except OSError:
        raise Refused('The live-restore state file cannot be read; inspect ' + str(path) + '.') from None
    try:
        doc = json.loads(raw)
    except ValueError:
        raise Refused('The live-restore state file is unreadable; inspect ' + str(path) + '.') from None
    if (not isinstance(doc, dict) or doc.get('schema_version') != 1
            or doc.get('stage') not in LIVE_STAGES
            or not re.fullmatch(r'[0-9a-f]{12}', str(doc.get('id', '')))
            or not isinstance(doc.get('staged_path'), str)
            or not isinstance(doc.get('previous_path'), str)):
        raise Refused('The live-restore state file is malformed; inspect ' + str(path) + '.')
    _validated_home_child(doc['staged_path'], LIVE_STAGE_RE)
    _validated_home_child(doc['previous_path'], LIVE_PREV_RE)
    if doc.get('rollback_discard_path') is not None:
        if not isinstance(doc['rollback_discard_path'], str):
            raise Refused('The live-restore state file is malformed; inspect ' + str(path) + '.')
        _validated_home_child(doc['rollback_discard_path'], LIVE_STAGE_RE)
    return doc


def _write_live_state(doc: dict):
    hp.STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic(live_restore_state_path(), json.dumps(doc, sort_keys=True) + '\n', 0o600)


def _require_no_unfinished_live_restore():
    state = _read_live_state()
    if state is not None and state['stage'] not in ('done', 'rolled_back'):
        if state['stage'] in ROLLBACK_STAGES:
            raise Refused('A live-restore rollback is already in progress (stage: ' + state['stage']
                          + '). Finish it with: sudo omctl host hermes restore --rollback apply')
        raise Refused('A live restore is already in progress (stage: ' + state['stage'] + ', revision '
                      + str(state.get('revision', ''))[:12] + '). Finish it with: '
                      'sudo omctl host hermes restore --continue apply  or go back with: '
                      'sudo omctl host hermes restore --rollback apply')


def _read_mountinfo() -> str:
    try:
        raw = pathlib.Path('/proc/self/mountinfo').read_text(encoding='utf-8', errors='replace')
    except OSError:
        raise Refused('Cannot read /proc/self/mountinfo to verify mount identity; nothing was changed.') from None
    if not raw.strip():
        raise Refused('Mount table is empty; cannot verify mount identity; nothing was changed.')
    return raw


def _mount_points() -> set[str]:
    pts = set()
    for line in _read_mountinfo().splitlines():
        fields = line.split(' ')
        if len(fields) >= 5:
            pts.add(re.sub(r'\\([0-7]{3})', lambda m: chr(int(m.group(1), 8)), fields[4]))
    return pts


def _check_home_mount():
    try:
        st_parent = os.lstat(hp.HOME)
    except OSError:
        raise Refused('The Hermes home parent folder is missing or unreadable; nothing was changed.') from None
    if stat.S_ISLNK(st_parent.st_mode) or not stat.S_ISDIR(st_parent.st_mode):
        raise Refused('The Hermes home parent folder is not a regular directory; nothing was changed.')
    if os.path.lexists(hp.HERMES_HOME):
        st_live = os.lstat(hp.HERMES_HOME)
        if stat.S_ISLNK(st_live.st_mode) or not stat.S_ISDIR(st_live.st_mode):
            raise Refused('The live Hermes home is not a regular directory; nothing was changed.')
        if st_live.st_dev != st_parent.st_dev:
            raise Refused('The live Hermes home is on another filesystem than its parent; atomic swap is impossible.')
        mounts = _mount_points()
        if str(hp.HERMES_HOME) in mounts or str(hp.HERMES_HOME.resolve()) in mounts:
            raise Refused('The live Hermes home is a mount point; atomic swap is impossible.')


def _unit_active() -> bool:
    import om_hermes_update as upd
    cur = str((upd.running() or {}).get('state') or '').strip()
    if cur in RUNNING:
        return True
    if cur in INACTIVE:
        return False
    raise Refused('Hermes service is in transitional or unknown state (' + (cur or 'empty')
                  + '); wait for it to settle and retry.')


def _unit_enabled() -> bool:
    p = run(['systemctl', 'is-enabled', hp.UNIT], check=False, timeout=30)
    lines = (p.stdout or '').strip().splitlines()
    val = lines[0].strip() if lines else ''
    if val not in ENABLED_STATES:
        raise Refused('Hermes service enablement state is unsupported or unknown; refusing live restore.')
    return val == 'enabled'


def _require_live_dir(why: str):
    if not os.path.lexists(hp.HERMES_HOME) or hp.HERMES_HOME.is_symlink() or not hp.HERMES_HOME.is_dir():
        raise Refused(why)


def _establish_hold_and_stop(state: dict):
    """Establish a verified persistent hold (disable if enabled) and require a settled stopped state."""
    if _unit_enabled():
        run(['systemctl', 'disable', hp.UNIT], timeout=60)
        if _unit_enabled():
            raise Refused('Could not disable ' + hp.UNIT + ' before moving Hermes state; nothing was moved.')
    if _unit_active():
        run(['systemctl', 'stop', hp.UNIT], timeout=120)
        if _unit_active():
            raise Refused('Hermes did not reach a settled stopped state; wait for it to settle and retry.')


def _restore_service(state: dict):
    """Start Hermes first (verifying active) if it was running, then re-enable if originally enabled."""
    import om_hermes_update as upd
    if state.get('was_active'):
        _require_live_dir('The live Hermes folder is missing; cannot start Hermes. Inspect ' + str(hp.HOME) + '.')
        run(['systemctl', 'start', hp.UNIT], timeout=120)
        cur = str((upd.running() or {}).get('state') or '').strip()
        if cur != 'active':
            raise Refused('Hermes did not come up active after start (unit state: ' + (cur or 'unknown')
                          + '); Hermes stays disabled and recovery remains retryable.')
    if state.get('was_enabled') and not _unit_enabled():
        run(['systemctl', 'enable', hp.UNIT], timeout=60)
        if not _unit_enabled():
            raise Refused('Could not re-enable ' + hp.UNIT + '; recovery remains retryable.')


def _run_live_preflight(copy_bytes: int) -> dict:
    """Check mount, symlinks, readability of live Hermes, and free space before any mutation."""
    import om_hermes_update as upd
    _check_home_mount()
    if os.path.lexists(hp.HERMES_HOME):
        props = hp.hardening() + ['BindReadOnlyPaths=' + str(hp.HERMES_HOME), 'PrivateNetwork=yes']
        env = {'LANG': 'C.UTF-8', 'PATH': '/usr/bin', 'USER': hp.USER, 'LOGNAME': hp.USER, 'HOME': '/tmp'}
        rc, out, err = upd.as_hermes(['/usr/bin/python3', '-I', str(INSTALLED / 'bin/om-assist-state'),
                                      'live-preflight', str(hp.HERMES_HOME)], props=props, env=env, timeout=300)
        pre = state_json(rc, out, err)
        if rc or pre.get('error'):
            raise Refused('Live preflight failed: ' + str(pre.get('error'))[:300] + '.')
    else:
        pre = {'exists': False, 'live_bytes': 0, 'credentials': 0, 'credentials_bytes': 0}
    needed = copy_bytes + int(pre.get('credentials_bytes') or 0) + LIVE_RESTORE_MARGIN
    fs = os.statvfs(hp.HOME)
    avail = fs.f_bavail * fs.f_frsize
    if avail < needed:
        raise Refused('Not enough free space for a staged live restore (need ' + str(needed // 1024**2)
                      + ' MiB, have ' + str(avail // 1024**2) + ' MiB); nothing was changed.')
    return pre


def _stage_live_candidate(clone: pathlib.Path, identity: str, op_id: str) -> tuple[pathlib.Path, dict]:
    """Create and verify a complete staged Hermes home beside the live one while Hermes stays untouched."""
    import om_hermes_update as upd
    ids = upd.account()
    if ids is None:
        raise Refused('OM Hermes is not installed; nothing was changed.')
    staged = hp.HOME / ('.hermes-restore-stage-' + op_id)
    if os.path.lexists(staged):
        raise Refused('Staging folder already exists; nothing was changed.')
    staged.mkdir(mode=0o700)
    os.chown(staged, *ids)
    try:
        props = hp.hardening() + ['BindReadOnlyPaths=' + str(clone), 'BindPaths=' + str(staged), 'PrivateNetwork=yes']
        argv = ['/usr/bin/python3', '-I', str(INSTALLED / 'bin/om-assist-state'), 'stage-live', str(clone), str(staged)]
        if os.path.lexists(hp.HERMES_HOME):
            props.append('BindReadOnlyPaths=' + str(hp.HERMES_HOME))
            argv.append(str(hp.HERMES_HOME))
        env = {'LANG': 'C.UTF-8', 'PATH': '/usr/bin', 'USER': hp.USER, 'LOGNAME': hp.USER, 'HOME': '/tmp'}
        rc, out, err = upd.as_hermes(argv, props=props, env=env, stdin=identity + '\n', timeout=1800)
        result = state_json(rc, out, err)
        if rc or result.get('error'):
            raise Refused('Staging the live restore failed: ' + str(result.get('error'))[:300]
                          + '. The live Hermes was not touched.')
        return staged, result
    except BaseException:
        shutil.rmtree(staged, ignore_errors=True)
        raise


def _verify_live_stage(staged: pathlib.Path, state: dict, source_home: pathlib.Path | None) -> dict:
    """Reconcile credentials against the stopped source and re-verify the staged candidate right before swap."""
    import om_hermes_update as upd
    expected = str(state.get('candidate_digest') or '')
    if not re.fullmatch(r'[0-9a-f]{64}', expected):
        raise Refused('The live-restore state file lacks a verification digest; run --rollback apply.')
    inert_folder = state.get('inert_folder') or '-'
    inert_kept = int((state.get('counts') or {}).get('kept') or 0)
    props = hp.hardening() + ['BindPaths=' + str(staged), 'PrivateNetwork=yes']
    argv = ['/usr/bin/python3', '-I', str(INSTALLED / 'bin/om-assist-state'), 'verify-live-stage',
            str(staged), expected, str(inert_folder), str(inert_kept)]
    if source_home is not None:
        if not os.path.lexists(source_home) or source_home.is_symlink() or not source_home.is_dir():
            raise Refused('The expected source Hermes folder is missing or invalid; inspect ' + str(hp.HOME) + '.')
        props.append('BindReadOnlyPaths=' + str(source_home))
        argv.append(str(source_home))
    env = {'LANG': 'C.UTF-8', 'PATH': '/usr/bin', 'USER': hp.USER, 'LOGNAME': hp.USER, 'HOME': '/tmp'}
    rc, out, err = upd.as_hermes(argv, props=props, env=env, timeout=300)
    res = state_json(rc, out, err)
    if rc or res.get('error'):
        raise Refused('Pre-swap verification failed: ' + str(res.get('error'))[:300] + '. Run --rollback apply.')
    return res


def admin_store():
    """The administrator's store (a seam for tests)."""
    import om_admin_store
    return om_admin_store.Store()


def bump_admin_epoch(revision):
    """A set-up administrator moves its epoch before a restore replaces anything, so no work requested
    against the state being replaced starts afterwards. Returns the new epoch, or None when the
    administrator is not set up (a 3.x store not yet migrated counts as set up)."""
    import om_admin_store
    store = admin_store()
    try:
        state = store.state()
        if not (state.get('setup') or state.get('activation')):
            return None
        return store.bump_epoch(by='omctl host hermes restore', reason='restore of ' + str(revision)[:12])['epoch']
    except (OSError, ValueError, KeyError, om_admin_store.StoreError) as e:
        raise Refused('The administrator epoch could not be moved (' + type(e).__name__ + '); nothing was restored.') from None


def _effective_live_stage(state: dict) -> str:
    """Compute the true stage from the directories if an earlier run stopped right after an atomic
    rename and before updating live-restore.json. Pure read-only."""
    stage = state['stage']
    staged = _validated_home_child(state['staged_path'], LIVE_STAGE_RE)
    prev = _validated_home_child(state['previous_path'], LIVE_PREV_RE)
    live_exists = os.path.lexists(hp.HERMES_HOME)
    staged_exists = os.path.lexists(staged)
    prev_exists = os.path.lexists(prev)
    had_prev = bool(state.get('had_previous_home'))
    if stage == 'stopped' and not live_exists and staged_exists and (prev_exists or not had_prev):
        return 'parked_old'
    if stage == 'parked_old' and live_exists and not staged_exists:
        return 'swapped'
    if stage in ('rollback_stopped', 'rollback_parked_new'):
        rb_from = state.get('rollback_from')
        move_prev = had_prev and rb_from in ('parked_old', 'swapped', 'paused', 'done')
        remove_rebuilt = (not had_prev) and rb_from in ('swapped', 'paused', 'done')
        discard_raw = state.get('rollback_discard_path')
        discard_exists = bool(discard_raw and os.path.lexists(_validated_home_child(discard_raw, LIVE_STAGE_RE)))
        if stage == 'rollback_stopped' and not live_exists and (discard_exists or not (move_prev or remove_rebuilt)):
            return 'rollback_parked_new'
        if stage == 'rollback_parked_new':
            if move_prev and live_exists and not prev_exists:
                return 'rollback_swapped'
            if remove_rebuilt and not live_exists:
                return 'rollback_swapped'
    return stage


def _reconcile_live_stage(state: dict) -> str:
    """Persist the reconciled stage into live-restore.json when directories moved ahead of it."""
    effective = _effective_live_stage(state)
    if effective != state['stage']:
        state['stage'] = effective
        _write_live_state(state)
    return effective


def _cleanup_older_previous_homes(keep: pathlib.Path):
    """Remove any superseded .hermes-restore-previous-* sibling after a newer restore completes."""
    if not hp.HOME.is_dir():
        return
    for entry in hp.HOME.iterdir():
        if entry != keep and LIVE_PREV_RE.fullmatch(entry.name) and not entry.is_symlink() and entry.is_dir():
            shutil.rmtree(entry, ignore_errors=True)


def _advance_live_restore(state: dict) -> int:
    """Execute remaining live-restore steps from `state`, writing state before/after each step.
    Any interruption leaves one complete Hermes and supports `--continue apply` or `--rollback apply`."""
    import om_hermes_update as upd
    staged = _validated_home_child(state['staged_path'], LIVE_STAGE_RE)
    prev = _validated_home_child(state['previous_path'], LIVE_PREV_RE)
    revision = state.get('revision')
    verified_in_run = False
    try:
        stage = _reconcile_live_stage(state)
        if stage == 'staged':
            _establish_hold_and_stop(state)
            state['stage'] = 'stopped'
            _write_live_state(state)
            stage = 'stopped'
        if stage == 'stopped':
            _check_home_mount()
            _establish_hold_and_stop(state)
            had_prev = bool(state.get('had_previous_home'))
            if had_prev:
                _require_live_dir('The expected live Hermes folder is missing; inspect ' + str(hp.HOME) + ' or run --rollback apply.')
                src = hp.HERMES_HOME
            else:
                if os.path.lexists(hp.HERMES_HOME):
                    raise Refused('A live Hermes folder appeared on this rebuilt server during restore; inspect '
                                  + str(hp.HOME) + ' and run --rollback apply.')
                src = None
            ver = _verify_live_stage(staged, state, src)
            counts = dict(state.get('counts') or {}, credentials_preserved=ver['credentials_preserved'],
                          jobs=ver['jobs'], waiting=ver['waiting'])
            state['counts'] = counts
            _write_live_state(state)
            verified_in_run = True
            if had_prev:
                if os.path.lexists(prev):
                    raise Refused('The previous-home destination already exists; inspect ' + str(hp.HOME) + '.')
                os.rename(hp.HERMES_HOME, prev)
            state['stage'] = 'parked_old'
            _write_live_state(state)
            stage = 'parked_old'
        if stage == 'parked_old':
            _establish_hold_and_stop(state)
            had_prev = bool(state.get('had_previous_home'))
            if os.path.lexists(hp.HERMES_HOME):
                raise Refused('The live Hermes path reappeared before swap; inspect ' + str(hp.HOME) + '.')
            if had_prev and (not os.path.lexists(prev) or prev.is_symlink() or not prev.is_dir()):
                raise Refused('The parked previous Hermes folder is missing; inspect ' + str(hp.HOME) + ' before continuing.')
            if not verified_in_run:
                ver = _verify_live_stage(staged, state, prev if had_prev else None)
                state['counts'] = dict(state.get('counts') or {}, credentials_preserved=ver['credentials_preserved'],
                                       jobs=ver['jobs'], waiting=ver['waiting'])
                _write_live_state(state)
            if not staged.is_dir() or staged.is_symlink():
                raise Refused('The staged restore folder is missing; run --rollback apply to restore the previous Hermes.')
            os.rename(staged, hp.HERMES_HOME)
            state['stage'] = 'swapped'
            _write_live_state(state)
            stage = 'swapped'
        if stage == 'swapped':
            _establish_hold_and_stop(state)
            _require_live_dir('The swapped live Hermes folder is missing; inspect ' + str(hp.HOME) + ' or run --rollback apply.')
            rc, _out, _err = upd.as_hermes(hp.guarded(hp.CURRENT, [hp.CURRENT / 'venv/bin/hermes', 'pause']),
                                           timeout=60, extra=['PrivateNetwork=yes'])
            if rc:
                # Never include raw Hermes stderr/stdout: it may contain a filename from the restored copy.
                raise Refused('The state was swapped, but pausing Hermes failed (exit ' + str(rc)
                              + '); Hermes stays stopped and held. Run --continue apply or --rollback apply.')
            state['stage'] = 'paused'
            _write_live_state(state)
            stage = 'paused'
        if stage == 'paused':
            _require_live_dir('The restored live Hermes folder is missing; inspect ' + str(hp.HOME) + ' or run --rollback apply.')
            _restore_service(state)
            state['stage'] = 'done'
            _write_live_state(state)
    except BaseException as e:
        with contextlib.suppress(OSError):
            record({'kind': 'restore', 'result': 'held', 'commit': revision,
                    'stage': state.get('stage'), 'reason': type(e).__name__})
        if isinstance(e, Refused):
            raise
        raise Refused('Live restore stopped at stage "' + str(state.get('stage')) + '" (' + type(e).__name__
                      + '). Resume with: sudo omctl host hermes restore --continue apply  or go back with: '
                      'sudo omctl host hermes restore --rollback apply') from None
    _cleanup_older_previous_homes(prev)
    record(dict({'kind': 'restore', 'result': 'restored', 'commit': revision, 'previous': str(prev)},
                **({'epoch': state['epoch']} if state.get('epoch') else {})))
    echo('✓ Restored ' + str(revision)[:12] + ' into live Hermes. Hermes is paused: schedules and new Telegram turns wait '
         'until you run hermes resume inside chat.')
    if state.get('had_previous_home'):
        echo('  Previous Hermes kept ' + str(prev) + ' (complete until you remove it or run another restore).')
        echo('  To go back           sudo omctl host hermes restore --rollback apply')
    for line in copy_lines(state.get('counts') or {}):
        echo(line)
    return 0


def live_restore_apply(clone: pathlib.Path, identity: str, revision: str, digest: str, check: dict) -> int:
    """Preflight under lock, stage & verify complete candidate beside live Hermes, record state
    first, then run the resumable atomic swap."""
    import om_hermes_update as upd
    with upd.management():
        if upd.chats():
            raise Refused('A Hermes chat is open; end it before restoring.')
        _require_no_unfinished_live_restore()
        _run_live_preflight(int(check.get('bytes') or 0))
        was_active = _unit_active()
        was_enabled = _unit_enabled()
        op_id = uuid.uuid4().hex[:12]
        staged, staged_counts = _stage_live_candidate(clone, identity, op_id)
        try:
            epoch = bump_admin_epoch(revision)
            if epoch is not None:
                echo('Moved the administrator epoch to ' + str(epoch) + ': nothing requested before the restore starts.')
            prev = hp.HOME / ('.hermes-restore-previous-' + op_id)
            state = {
                'schema_version': 1,
                'id': op_id,
                'revision': revision,
                'digest': digest,
                'stage': 'staged',
                'staged_path': str(staged),
                'previous_path': str(prev),
                'had_previous_home': os.path.lexists(hp.HERMES_HOME),
                'was_active': was_active,
                'was_enabled': was_enabled,
                'epoch': epoch,
                'candidate_digest': staged_counts.get('candidate_digest'),
                'inert_folder': staged_counts.get('inert_folder'),
                'counts': staged_counts,
            }
            _write_live_state(state)
        except BaseException:
            shutil.rmtree(staged, ignore_errors=True)
            raise
        return _advance_live_restore(state)


def restore_continue(do_apply: bool) -> int:
    """Continue an interrupted `--target live` restore from `live-restore.json`."""
    import om_hermes_update as upd
    state = _read_live_state()
    if state is None or state['stage'] in ('done', 'rolled_back'):
        raise Refused('No interrupted live restore to continue.')
    stage = _effective_live_stage(state)
    if stage in ROLLBACK_STAGES:
        raise Refused('A live-restore rollback is already in progress (stage: ' + stage
                      + '). Finish it with: sudo omctl host hermes restore --rollback apply')
    echo('OM Hermes LIVE RESTORE CONTINUE ' + ('' if do_apply else 'PLAN'))
    echo('  Revision             ' + str(state.get('revision', ''))[:12])
    echo('  Current stage        ' + stage)
    if not do_apply:
        echo('\nNo changes made. Apply with: sudo omctl host hermes restore --continue apply')
        return 0
    with upd.management():
        if upd.chats():
            raise Refused('A Hermes chat is open; end it before continuing a restore.')
        state = _read_live_state()
        if state is None or state['stage'] in ('done', 'rolled_back'):
            raise Refused('No interrupted live restore to continue.')
        if _effective_live_stage(state) in ROLLBACK_STAGES:
            raise Refused('A live-restore rollback is already in progress; finish it with: '
                          'sudo omctl host hermes restore --rollback apply')
        return _advance_live_restore(state)


def restore_rollback(do_apply: bool) -> int:
    """Roll back an interrupted or completed `--target live` restore, restoring the kept previous Hermes."""
    import om_hermes_update as upd
    state = _read_live_state()
    if state is None or state['stage'] == 'rolled_back':
        raise Refused('No live restore is available to roll back.')
    prev = _validated_home_child(state['previous_path'], LIVE_PREV_RE)
    stage = _effective_live_stage(state)
    had_prev = bool(state.get('had_previous_home'))
    rb_from = state.get('rollback_from') if stage in ROLLBACK_STAGES else stage
    needs_prev = had_prev and rb_from in ('parked_old', 'swapped', 'paused', 'done') and stage != 'rollback_swapped'
    if needs_prev and not os.path.lexists(prev):
        raise Refused('The kept previous Hermes folder is missing (' + str(prev) + '); cannot roll back.')
    echo('OM Hermes LIVE RESTORE ROLLBACK ' + ('' if do_apply else 'PLAN'))
    echo('  Revision             ' + str(state.get('revision', ''))[:12])
    echo('  Current stage        ' + stage)
    if had_prev:
        echo('  Previous Hermes      ' + str(prev))
    if not do_apply:
        echo('\nNo changes made. Apply with: sudo omctl host hermes restore --rollback apply')
        return 0
    with upd.management():
        if upd.chats():
            raise Refused('A Hermes chat is open; end it before rolling back a restore.')
        state = _read_live_state()
        if state is None or state['stage'] == 'rolled_back':
            raise Refused('No live restore is available to roll back.')
        staged = _validated_home_child(state['staged_path'], LIVE_STAGE_RE)
        prev = _validated_home_child(state['previous_path'], LIVE_PREV_RE)
        stage = _reconcile_live_stage(state)
        _check_home_mount()
        had_prev = bool(state.get('had_previous_home'))
        if stage not in ROLLBACK_STAGES:
            if had_prev and stage in ('parked_old', 'swapped', 'paused', 'done') and not os.path.lexists(prev):
                raise Refused('The kept previous Hermes folder is missing (' + str(prev) + '); cannot roll back.')
            if stage in ('swapped', 'paused', 'done') and not state.get('rollback_epoch_bumped'):
                rb_epoch = bump_admin_epoch('rollback-' + str(state.get('revision', ''))[:12])
                state['rollback_epoch_bumped'] = True
                state['rollback_epoch'] = rb_epoch
                if rb_epoch is not None:
                    echo('Moved the administrator epoch to ' + str(rb_epoch) + ': nothing requested before rollback starts.')
            state['rollback_from'] = stage
            state['rollback_discard_path'] = str(hp.HOME / ('.hermes-restore-stage-' + uuid.uuid4().hex[:12]))
            state['stage'] = 'rolling_back'
            _write_live_state(state)
            stage = 'rolling_back'
        discard = _validated_home_child(state['rollback_discard_path'], LIVE_STAGE_RE)
        rb_from = state.get('rollback_from')
        move_prev = had_prev and rb_from in ('parked_old', 'swapped', 'paused', 'done')
        remove_rebuilt = (not had_prev) and rb_from in ('swapped', 'paused', 'done')
        try:
            if stage == 'rolling_back':
                _establish_hold_and_stop(state)
                state['stage'] = 'rollback_stopped'
                _write_live_state(state)
                stage = 'rollback_stopped'
            if stage == 'rollback_stopped':
                _establish_hold_and_stop(state)
                if move_prev and not os.path.lexists(prev):
                    raise Refused('The kept previous Hermes folder is missing (' + str(prev) + '); cannot roll back.')
                if (move_prev or remove_rebuilt) and os.path.lexists(hp.HERMES_HOME):
                    os.rename(hp.HERMES_HOME, discard)
                state['stage'] = 'rollback_parked_new'
                _write_live_state(state)
                stage = 'rollback_parked_new'
            if stage == 'rollback_parked_new':
                _establish_hold_and_stop(state)
                if move_prev:
                    if os.path.lexists(hp.HERMES_HOME):
                        raise Refused('The live Hermes path reappeared during rollback; inspect ' + str(hp.HOME) + '.')
                    if not os.path.lexists(prev):
                        raise Refused('The kept previous Hermes folder is missing (' + str(prev) + '); cannot roll back.')
                    os.rename(prev, hp.HERMES_HOME)
                elif had_prev and not os.path.lexists(hp.HERMES_HOME):
                    raise Refused('Neither the previous Hermes nor the live Hermes folder exists; inspect ' + str(hp.HOME) + '.')
                state['stage'] = 'rollback_swapped'
                _write_live_state(state)
                stage = 'rollback_swapped'
            if stage == 'rollback_swapped':
                if had_prev:
                    _require_live_dir('The live Hermes folder is missing during rollback recovery; inspect ' + str(hp.HOME) + '.')
                elif os.path.lexists(hp.HERMES_HOME):
                    raise Refused('A live Hermes folder reappeared while undoing a rebuild; inspect ' + str(hp.HOME) + '.')
                _restore_service(state)
                if os.path.lexists(staged):
                    shutil.rmtree(staged, ignore_errors=True)
                if os.path.lexists(discard):
                    shutil.rmtree(discard, ignore_errors=True)
                state['stage'] = 'rolled_back'
                _write_live_state(state)
        except BaseException as e:
            with contextlib.suppress(OSError):
                record({'kind': 'restore', 'result': 'rollback_held', 'commit': state.get('revision'),
                        'stage': state.get('stage'), 'reason': type(e).__name__})
            if isinstance(e, Refused):
                raise
            raise Refused('Live restore rollback stopped at stage "' + str(state.get('stage')) + '" (' + type(e).__name__
                          + '). Retry with: sudo omctl host hermes restore --rollback apply') from None
        record(dict({'kind': 'restore', 'result': 'rolled_back', 'commit': state.get('revision')},
                    **({'epoch': state['rollback_epoch']} if state.get('rollback_epoch') else {})))
        echo('✓ Rolled back live restore; the previous Hermes state is back in place.')
        return 0
