"""`omctl host hermes preserve|restore`: publish and recover OM Hermes personal state.

Readable persona, memory and skills go to ordinary Git; each history store goes to Git LFS
as one age-encrypted component, to the private state repository's main. Manual only:
nothing schedules it, and ordinary Hermes updates never need it.

Split of work: the snapshot is built as ce-hermes in a PrivateNetwork unit (SQLite backup,
tar, zstd, age to the public recipient); root only commits, pushes and reads back, in a
root-only checkout, with a repository-scoped deploy key, hooks off, a fixed LFS endpoint
and GitHub's pinned host key. An incomplete capture never advances main, and an uncertain
push is never reported as published.
"""
from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import pathlib
import re
import shutil
import stat
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import uuid

import ce_hermes_paths as hp
from ce_core import (DEV_HOST, INSTALLED, atomic, iso_now, local_time, preserve_destroy_transport,
                     preserve_read_transport, preserve_state_settings, run)
from ce_dev.style import echo

REPO_DIR = hp.PRESERVE / 'repo'
#: The encrypted component of skill files kept as earlier stock (ce_hermes_state.STOCK_EARLIER).
STOCK_EARLIER = 'skills-earlier'
#: The encrypted component of files with credential-shaped text (ce_hermes_state.FLAGGED).
FLAGGED = 'flagged'
SKILL_SOURCE_NAMES = ('hermes', 'hermes-optional', 'hermes-scripts', 'ce')
STAGING = hp.PRESERVE / 'staging'
KNOWN_HOSTS = hp.PRESERVE / 'known_hosts'
LFS_PATTERN = 'payload/*.age filter=lfs diff=lfs merge=lfs -text\n'
POINTER = re.compile(r'version https://git-lfs\.github\.com/spec/v1\noid sha256:([0-9a-f]{64})\nsize (\d+)\n?\Z')
RESTORE_TEXT = f"""# Restoring OM Hermes

This repository holds manually preserved OM Hermes state from {DEV_HOST}, written only by
`omctl host hermes preserve apply`.

- `readable/`: persona (SOUL.md), memories, personal and edited skills, personal scripts and a
  sanitized config. Unmodified Hermes and OS files are not copied: `manifest.json` lists them
  under `reconstructible`, and a restore rebuilds them from the installed releases.
- `payload/`: one age-encrypted component per history store (Git LFS), and one, `flagged`, for files
  that would be readable but hold text shaped like a credential. The private identity is
  kept off the machine by the owner; the repository never holds it.
- `manifest.json`: what each component holds, its logical digest, the recovery recipient
  fingerprint, what was excluded, and the symlinks a restore recreates.

Restore: the private identity never goes to {DEV_HOST}. Decrypt on the owner's machine and
import (docs/agents/HERMES.md, "Preservation and restore"):

    sudo omctl host hermes restore --import-prepare        # a transport key; prints its recipient
    pwsh -NoProfile -File .\\machines\\windows\\Export-HermesRestore.ps1 -Revision <commit> -Recipient <age1...> -Identity <file> -Out <dir> -Repository "<your state repository>" -Apply
    Use state_repo in /etc/ce-dev/hermes.json for the repository.
    sudo omctl host hermes restore --import <dir> --target scratch apply   # or --target live

Credentials and the Telegram bot token are never preserved: sign in and store the token again
afterwards (`sudo omctl host hermes telegram apply`).
A restored Hermes is paused (schedules and new turns) until you run `hermes resume` in chat.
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
            '-c', 'user.name=OM Hermes preservation', '-c', f'user.email=ce-hermes@{DEV_HOST}.invalid']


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


def private(repo) -> bool:
    """A repository the deploy key can read but anonymous GitHub API calls cannot see is private."""
    try:
        urllib.request.urlopen(urllib.request.Request('https://api.github.com/repos/' + repo,
                                                      headers={'User-Agent': 'omctl'}), timeout=20)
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
    run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-C', f'ce-hermes-preserve@{DEV_HOST}', '-f', str(hp.DEPLOY_KEY)],
        stdout=subprocess.DEVNULL)
    os.chmod(hp.DEPLOY_KEY, 0o600)
    public = hp.DEPLOY_KEY.with_suffix('.pub')
    echo('Created the preservation deploy key. Add its public half, once, from an owner shell:\n\n'
         '  sudo cat ' + str(public) + ' | gh repo deploy-key add - --repo ' + settings['state_repo']
         + f' --allow-write --title ce-hermes@{DEV_HOST}-' + time.strftime('%Y%m%d') + '\n\nthen rerun: ' + rerun)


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


def checkout(repo, branch, folder=None) -> pathlib.Path:
    """The root-only working copy, at the remote's main; created on first use. `folder` is another
    root-only working copy of the same repository (OM Browser's, for its own branch)."""
    folder = folder or REPO_DIR
    ensure_known_hosts()
    existing = (folder / '.git').is_dir()
    if not existing:
        if folder.exists():
            raise Refused(str(folder) + ' exists but is not a checkout; inspect it, it is never overwritten.')
        git(repo, hp.PRESERVE, 'clone', '-q', '--no-checkout', remote_url(repo), str(folder), timeout=300)
    if not verify_origin(repo, folder):
        if existing:
            # An old checkout has no binding. Editing origin must not make local history
            # eligible for reconciliation at a new destination, including on a later branch switch.
            local = git(repo, folder, 'for-each-ref', '--format=%(objectname)%09%(refname)', 'refs/heads').stdout
            remote = git(repo, None, 'ls-remote', '--heads', remote_url(repo), timeout=60).stdout
            if not local or not set(local.splitlines()).issubset(remote.splitlines()):
                raise Refused('Cannot match legacy checkout history to ' + repo + '. Please inspect '
                              + str(folder) + ' and keep it aside before retrying.')
        git(repo, folder, 'config', '--local', 'preserve.destination', remote_url(repo))
    git(repo, folder, 'fetch', '-q', '--prune', 'origin', '+refs/heads/*:refs/remotes/origin/*', timeout=300)
    return folder


def _sizes(repo, blobs, folder=None) -> dict[str, int]:
    sizes = {}
    if blobs:
        out = git(repo, folder or REPO_DIR, 'cat-file', '--batch', input='\n'.join(blobs) + '\n').stdout
        for m in re.finditer(r'oid sha256:([0-9a-f]{64})\nsize (\d+)', out):
            sizes[m[1]] = int(m[2])
    return sizes


def lfs_payload(path) -> bool:
    """An encrypted LFS payload of any lane: Hermes's payload/*.age, OM Browser's ce-browser/payload/*.age.
    GitHub meters the repository's LFS as one, so every lane counts against the same cap."""
    return path.endswith('.age') and (path.startswith('payload/') or '/payload/' in path)


def pointer_sizes(repo, folder=None) -> dict[str, int]:
    """Every distinct LFS object referenced anywhere in history, on every branch, from the pointer files."""
    p = git(repo, folder or REPO_DIR, 'rev-list', '--objects', '--all', check=False)
    blobs = []
    for line in p.stdout.splitlines():
        oid, _, path = line.partition(' ')
        if lfs_payload(path):
            blobs.append(oid)
    return _sizes(repo, blobs, folder)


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


def cleaned(text) -> str:
    """Words for the person or a record that may carry a file name: nothing credential-shaped stays in them."""
    from ce_redact import sanitize
    return sanitize(str(text))[0]


def unreadable(what, rc, *output) -> str:
    """The state program gave no answer: its own words may hold half a file name, so none are repeated."""
    full = DISK_FULL.search(' '.join(str(o) for o in output))
    return (what + ' gave no readable answer (exit status ' + str(rc) + (', ' + full[0] if full else '')
            + '); nothing was published.')


def stop(phase_name, left, why):
    why = cleaned(why)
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
            why = 'the disk is full (' + cleaned(e)[-240:] + ')'
        elif every:
            why = cleaned(e)[-300:] if isinstance(e, Refused) else type(e).__name__ + ': ' + cleaned(e)[-240:]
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
        problems.append('age_recipient is not set in /etc/ce-dev/hermes.json (the public half of your '
                        'off-machine recovery identity).')
    if settings['lfs_cap_bytes'] is None:
        problems.append('lfs_cap_bytes is not set in /etc/ce-dev/hermes.json: set it only after confirming '
                        'the GitHub LFS budget allows no overage. Unknown capacity refuses publication.')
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
    import ce_hermes_update as upd
    rc, out, err = upd.as_hermes(['/usr/bin/python3', '-I', str(INSTALLED / 'bin/ce-assist-state'), 'inventory'],
                                 extra=['PrivateNetwork=yes'], timeout=300)
    try:
        return json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise Refused(unreadable('The Hermes state inventory', rc, out, err)) from None


def render_inventory(inv) -> list[str]:
    counts, sizes = {}, {}
    for row in inv.get('rows', []):
        counts[row['class']] = counts.get(row['class'], 0) + 1
        sizes[row['class']] = sizes.get(row['class'], 0) + row['bytes']
    names = {'readable': 'readable Git files (personal and edited)',
             'reconstructible': 'unmodified shipped files (rebuilt, not copied)',
             'db': 'history databases (encrypted, one component each)',
             'sessions': 'session files (encrypted)', 'supporting': 'other supporting files (encrypted)',
             'excluded': 'excluded (credentials, pairing, caches, logs, runtime)'}
    return ['  ' + names[k].ljust(56) + str(counts[k]).rjust(6) + ' files ' + str(sizes[k] // 1024).rjust(9) + ' KiB'
            for k in names if k in counts]


def preserve_main(do_apply) -> int:
    import ce_hermes_update as upd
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
    for e in inv.get('errors', []):
        echo('  cannot capture: ' + cleaned(e))
    for p in pre['problems']:
        echo('  ✕ ' + p)
    if inv.get('errors'):
        pre['problems'].append('Some files cannot be captured; the preservation would be incomplete.')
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
    import ce_hermes_update as upd
    repo, branch = settings['state_repo'], settings['branch']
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
            resume(repo, head, pending['commit'], local, branch)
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
            return publish(repo, branch, head, staging, result, settings)
        finally:
            shutil.rmtree(staging, ignore_errors=True)


def resume(repo, head, commit, local, branch=None):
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
            record(dict({'result': 'published', 'commit': commit, 'repo': repo, 'resumed': 'readback'},
                        **commit_facts(repo, commit), **({'branch': branch} if branch else {})))
        clear_pending()
    elif commit != local:
        raise Refused('Pending preservation is absent from the branch. Please inspect ' + str(pending_path()) + '.')


def capture(staging, recipient, previous) -> dict:
    """Pause only ce-hermes.service for a consistent capture and resume it before uploading."""
    import ce_hermes_update as upd
    ids = upd.account()
    staging.mkdir(parents=True, mode=0o700)
    os.chown(staging, *ids)
    prev = staging / 'previous.json'
    prev.write_text(json.dumps(previous))
    os.chown(prev, *ids)
    was_active = upd.running()['state'] in RUNNING
    if was_active:
        echo('Pausing ce-hermes.service for a consistent capture (Orca is not touched) ...')
        run(['systemctl', 'stop', hp.UNIT], timeout=120)
    try:
        # A list of every file, made in a run of its own while Hermes is paused: publish checks the capture against it.
        rc, out, err = upd.as_hermes(['/usr/bin/python3', '-I', str(INSTALLED / 'bin/ce-assist-state'), 'snapshot',
                                      str(prev)],
                                     extra=['BindPaths=' + str(staging), 'PrivateNetwork=yes'], timeout=1800,
                                     kind='snapshot')
        try:
            snapshot = json.loads(out.strip().splitlines()[-1])
        except (ValueError, IndexError):
            raise Refused(unreadable('The list of the Hermes files', rc, out, err)) from None
        if snapshot.get('error') or snapshot.get('errors') or not all(k in snapshot for k in ('rows', 'excluded', 'parts', 'links')):
            raise Refused('Capture incomplete; the list of the Hermes files failed and nothing was published: '
                          + cleaned(snapshot.get('error') or snapshot.get('errors'))[:400])
        rc, out, err = upd.as_hermes(['/usr/bin/python3', '-I', str(INSTALLED / 'bin/ce-assist-state'), 'capture',
                                      str(staging), recipient, str(prev)],
                                     extra=['BindPaths=' + str(staging), 'PrivateNetwork=yes'], timeout=1800,
                                     kind='snapshot')
    finally:
        if was_active:
            run(['systemctl', 'start', hp.UNIT], check=False, timeout=120)
            echo('Resumed ce-hermes.service before uploading.')
    try:
        result = json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise Refused(unreadable('The capture', rc, out, err)) from None
    if result.get('error') or not result.get('complete'):
        raise Refused('Capture incomplete; nothing was published: ' + cleaned(result.get('error') or result.get('errors'))[:400])
    return dict(result, snapshot=snapshot)


def safe_rel(rel) -> str:
    """A normalised relative path: one spelling per file, so no check can be sidestepped."""
    parts = pathlib.PurePosixPath(rel).parts if isinstance(rel, str) else ()
    if (not parts or rel.startswith('/') or '..' in parts or str(pathlib.PurePosixPath(rel)) != rel
            or any(p.startswith('.git') or p == '.lfsconfig' for p in parts)):
        raise Refused('Unsafe path in the capture: ' + cleaned(repr(rel))[:120])
    return rel


def read_regular(path: pathlib.Path, limit=512 * 1024**2) -> bytes:
    """Read a file ce-hermes wrote without following anything it could have swapped in."""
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


def skill_sources() -> dict:
    """The installed trees root checks each reconstructible claim against: the same ones the
    capture read as ce-hermes."""
    return {'hermes': hp.CURRENT / 'src/skills', 'hermes-optional': hp.CURRENT / 'src/optional-skills',
            'hermes-scripts': hp.CURRENT / 'src/scripts', 'ce': INSTALLED / 'templates/hermes-seed/skills'}


def verify_reconstructible(entries, readable_paths) -> list:
    """Every reconstructible file the capture reported, proven by root against the installed
    release it names: a path that release fills, never also readable, and byte-for-byte what that release holds.
    A claim that does not hold is refused, never published as a gap in the preservation."""
    roots, seen = skill_sources(), set()
    if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        raise Refused('The capture sent a malformed reconstructible list; nothing was published.')
    for e in entries:
        rel = safe_rel(e.get('path'))
        root = roots.get(e.get('source'))
        sub = hp.source_sub(e.get('source'), rel)
        if not sub or root is None or rel in readable_paths or rel in seen:
            raise Refused('The capture listed ' + rel + ' as reconstructible, which it cannot be.')
        seen.add(rel)
        path = root / sub
        real, top = os.path.realpath(path), os.path.realpath(root)
        try:
            data = read_regular(pathlib.Path(real)) if real.startswith(top + os.sep) else None
        except (OSError, Refused):
            data = None
        if data is None or hashlib.sha256(data).hexdigest() != e.get('sha256'):
            raise Refused('The capture listed ' + rel + ' as an unmodified ' + str(e.get('source')) + ' file, '
                          'but the installed release does not hold those bytes; nothing was published.')
    return sorted(({'path': e['path'], 'sha256': e['sha256'], 'source': e['source']} for e in entries),
                  key=lambda e: e['path'])


def capture_previous(repo, head) -> dict:
    """Pass the published recipient fingerprint and component digests, and the shipped files
    proved unmodified stock in the published preservation."""
    prev = previous_manifest(repo, head)
    entries = [e for key in ('reconstructible', 'stock_earlier') for e in
               (prev.get(key) if isinstance(prev.get(key), list) else [])]
    # Only a well-formed entry gives standing: a digest and a known source, never a gap to match.
    proven = {e['path']: [e['sha256'], e['source']] for e in entries
              if isinstance(e, dict) and isinstance(e.get('path'), str) and e.get('source') in SKILL_SOURCE_NAMES
              and hp.source_sub(e['source'], e['path']) and re.fullmatch(r'[0-9a-f]{64}', str(e.get('sha256')))}
    components = prev.get('components') if isinstance(prev.get('components'), dict) else {}
    return {'components': components, 'proven': proven, 'recipient_sha256': prev.get('recipient_sha256')}


def verify_stock_earlier(entries, components, taken, proven) -> list:
    """Shipped files kept encrypted as earlier stock: each must be a path and digest the published
    preservation proved unmodified stock, and the component must hold exactly those paths."""
    if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        raise Refused('The capture sent a malformed earlier-stock list; nothing was published.')
    paths = []
    for e in entries:
        rel = safe_rel(e.get('path'))
        if rel in taken or rel in paths or proven.get(rel) != [e.get('sha256'), e.get('source')]:
            raise Refused('The capture kept ' + rel + ' as unmodified earlier stock, which the published '
                          'preservation does not show; nothing was published.')
        paths.append(rel)
    component = components.get(STOCK_EARLIER)
    held = sorted(component.get('paths', [])) if isinstance(component, dict) else []
    if held != sorted(paths):
        raise Refused('The earlier-stock component does not hold exactly the files listed; nothing was published.')
    return sorted(({'path': e['path'], 'sha256': e['sha256'], 'source': e['source']} for e in entries),
                  key=lambda e: e['path'])


def verify_flagged(components, taken) -> list:
    """The paths of the files the capture encrypted for their credential-shaped text. The manifest and the
    record never name them; the person is told."""
    component = components.get(FLAGGED)
    if component is None:
        return []
    listed = component.get('paths') if isinstance(component, dict) else None
    if not isinstance(listed, list) or not listed:
        raise Refused('The capture sent a malformed list of encrypted files; nothing was published.')
    paths = sorted(safe_rel(rel) for rel in listed)
    if len(set(paths)) != len(paths) or set(paths) & taken:
        raise Refused('The capture sent a file both encrypted and in another part; nothing was published.')
    return paths


def refuse_names(paths):
    """A file name that itself looks like a credential stops everything before any message can show it."""
    if secret_findings({'names': json.dumps([{'path': str(rel)} for rel in paths], indent=2).encode()}):
        raise Refused('A file name in the Hermes home holds credential-shaped text; it is not shown here. Rename the '
                      'file and preserve again. Nothing was published.')


def captured_paths(result) -> list:
    """Every path the capture reports, in whatever part. The settings summary it makes is no file of the home, unless
    the home has a file of that name."""
    try:
        made = not any(row['path'] == 'config.yaml.sanitized' for row in result['snapshot']['rows'])
        rows = [row['path'] for key in ('readable', 'reconstructible', 'links') for row in result[key]]
        return ([rel for rel in rows if not (made and rel == 'config.yaml.sanitized')]
                + [rel for component in result['components'].values() for rel in component['paths']])
    except (KeyError, TypeError, AttributeError):
        raise Refused('The capture sent a malformed list of files; nothing was published.') from None


def verify_complete(result):
    """The capture is exactly what the separate list says: every file in one part, with its type, bytes and execute
    bit, and every encrypted part with those members and that content, a reused one too."""
    def differs(what):
        return Refused('The capture and the separate list of the Hermes files differ (' + what + '); nothing was '
                       'published. Preserve again.')
    listed = result['snapshot']
    want = {row['path']: row for row in listed['rows']}
    paths, parts = captured_paths(result), listed['parts']
    if len(result['excluded']) != listed['excluded']:
        raise differs('the number of files that are never copied')
    if len(paths) != len(set(paths)) or set(paths) != set(want):
        raise differs(str(len(set(want) - set(paths))) + ' missing, ' + str(len(set(paths) - set(want))) + ' unexpected')
    if ({name: (sorted(c['paths']), c.get('digest')) for name, c in result['components'].items()}
            != {name: (sorted(c['paths']), c['digest']) for name, c in parts.items()}):
        raise differs('an encrypted part')
    if sorted((k['path'], str(k.get('target'))) for k in result['links']) != sorted((k['path'], k['target']) for k in listed['links']):
        raise differs('the links')
    # Root's own reading of the list: what is flagged is encrypted, and no listed link leads to it.
    earlier = {row['path'] for row in result['stock_earlier']}
    hidden = {rel for rel, row in want.items() if row.get('flagged') and rel not in earlier}
    hidden |= {rel for rel, row in want.items() if row['link'] and row['resolves'] in hidden}
    if hidden != set((parts.get(FLAGGED) or {'paths': []})['paths']):
        raise differs('the flagged files')
    for key, kind in (('readable', 'readable'), ('reconstructible', 'reconstructible'), ('stock_earlier', 'readable')):
        for row in result[key]:
            seen = want.get(row['path'])
            if seen is None:
                continue                 # the settings summary
            if (seen['class'] != kind or seen.get('sha256') != row['sha256']
                    or key == 'readable' and bool(row.get('executable')) != seen.get('executable')):
                raise differs('a file')


def finished_files() -> dict[str, bytes]:
    """Every readable file as it now stands in the checkout, about to be committed, and the manifest."""
    files = {str(p.relative_to(REPO_DIR)): p.read_bytes() for p in sorted((REPO_DIR / 'readable').rglob('*'))
             if not p.is_dir()}
    return dict(files, **{'manifest.json': (REPO_DIR / 'manifest.json').read_bytes()})


def refuse_findings(files):
    """The last word on what may be read by anyone with the repository: every flagged file by name, or nothing."""
    findings = secret_findings(files)
    if findings:
        raise Refused('Readable output holds credential-shaped text in ' + str(len(findings)) + ' file(s): '
                      + ', '.join(refusal_hint(f.removeprefix('readable/')) for f in findings) + '. The capture should have encrypted them. '
                      'Nothing was published.')


def commit_facts(repo, commit) -> dict:
    """What the record keeps of a commit, also when an interrupted one is finished later: when its state was
    taken, and how many files it moved out of the readable part."""
    component = (previous_manifest(repo, commit).get('components') or {}).get(FLAGGED) or {}
    return {'copied_at': git(repo, REPO_DIR, 'log', '-1', '--format=%cI', commit).stdout.strip(),
            'flagged_files': component.get('files', 0)}


def flagged_lines(paths, summary=False) -> list[str]:
    """What the person is told about files kept out of the readable part: names, never their text."""
    out = []
    if paths:
        out += ['  ! ' + str(len(paths)) + ' file(s) hold text shaped like a credential, or link to such a file:',
                *('      ' + refusal_hint(rel) for rel in paths),
                '    They go into the encrypted part, and a restore brings them back. If one holds a real credential, take '
                'it out of Hermes.']
    if summary:
        out.append('  ! The readable summary of the settings (config.yaml.sanitized) holds text shaped like a credential, so '
                   'it is left out. config.yaml itself is in the encrypted part.')
    return out


def secret_findings(files: dict[str, bytes]) -> list[str]:
    """Credential-shaped text in the readable tree. Scanning cannot prove prose is clean."""
    from ce_redact import sanitize
    found = []
    for rel, data in files.items():
        text = data.decode(errors='replace')
        if sanitize(text)[1]:
            found.append(rel)
    return found


def manifest_of(result, sizes, recipient_sha256) -> dict:
    """No timestamps: an unchanged state must produce an unchanged manifest.

    Schema 2 adds `reconstructible` and `stock_earlier`; a release that cannot rebuild those must
    refuse it rather than restore without them. It also names no file inside an encrypted
    component or an excluded folder: those names can carry identities (a WhatsApp session file is
    named after the contact), and the encrypted archive holds them anyway. A database component
    keeps its one path, which restore checks."""
    excluded = {}
    for e in result['excluded']:
        excluded[e['rule']] = excluded.get(e['rule'], 0) + 1
    return {'schema_version': 2, 'layout': 'readable/ + payload/*.tar.zst.age (Git LFS)',
            'recipient_sha256': recipient_sha256,
            'readable': result['readable_verified'],
            'reconstructible': result['reconstructible_verified'],
            'stock_earlier': result['stock_earlier_verified'],
            'components': {name: dict({'file': c['file'], 'digest': c['digest'], 'bytes': sizes.get(name)},
                                      **({'paths': c['paths']} if name.startswith('db-') else {'files': len(c['paths'])}))
                           for name, c in sorted(result['components'].items())},
            'excluded': [{'rule': rule, 'files': n} for rule, n in sorted(excluded.items())],
            'links': sorted(result['links'], key=lambda link: link['path']),
            'missing_media_files': sum(n for rule, n in excluded.items() if rule in ('audio_cache/', 'image_cache/'))}


def refusal_hint(rel) -> str:
    """Where a flagged file stands, when a release ships the same path."""
    subs = ((root, hp.source_sub(source, rel)) for source, root in skill_sources().items())
    if any(sub and (root / sub).is_file() for root, sub in subs):
        return rel + ' (differs from the installed release: edited, or shipped by an earlier one)'
    return rel


def publish(repo, branch, head, staging, result, settings) -> int:
    # Everything the capture sent is checked, and the manifest built, before the repository
    # changes: a refusal leaves it as it was.
    previous = capture_previous(repo, head)
    # Before any message can hold a name. A file that is never copied (a cache, a login) does not stop the copy for
    # its name: it is only counted, by its rule.
    refuse_names(captured_paths(result) + [row['path'] for row in result['snapshot']['rows']]
                 + [row.get('path') for row in result.get('stock_earlier', []) if isinstance(row, dict)])
    readable, rows = {}, []
    for row in result['readable']:
        rel = safe_rel(row.get('path') if isinstance(row, dict) else None)
        data = read_regular(staging / 'readable' / rel)
        if hashlib.sha256(data).hexdigest() != row.get('sha256'):
            raise Refused('A readable file changed after capture: ' + rel)
        readable[rel] = data
        rows.append(dict({'path': rel, 'sha256': row['sha256'], 'bytes': len(data)},
                         **({'executable': True} if row.get('executable') is True else {})))
    result['readable_verified'] = sorted(rows, key=lambda r: r['path'])
    result['reconstructible_verified'] = verify_reconstructible(result.get('reconstructible', []), set(readable))
    result['stock_earlier_verified'] = verify_stock_earlier(
        result.get('stock_earlier', []), result['components'],
        set(readable) | {e['path'] for e in result['reconstructible_verified']}, previous['proven'])
    flagged = verify_flagged(result['components'], set(readable) | {
        e['path'] for key in ('reconstructible_verified', 'stock_earlier_verified') for e in result[key]})
    verify_complete(result)
    refuse_findings(readable)
    old = previous['components']
    recipient_sha256 = hp.recipient_sha256(settings['age_recipient'])
    payload, sizes, reused = {}, {}, {}
    for name, c in result['components'].items():
        rel = safe_rel(c.get('file'))
        if (rel != 'payload/' + name + '.tar.zst.age' or not re.fullmatch(r'(?:tar|rows):[0-9a-f]{64}', str(c.get('digest')))
                or not isinstance(c.get('paths'), list) or not c['paths']
                or (name.startswith('db-') and (len(c['paths']) != 1 or safe_rel(c['paths'][0]) != c['paths'][0]))):
            raise Refused('The capture sent a malformed component ' + repr(name)[:60] + '; nothing was published.')
        if c.get('reused'):
            if previous.get('recipient_sha256') != recipient_sha256:
                raise Refused('Cannot reuse component ' + name
                              + ' without proof of its recovery recipient; nothing was published.')
            prior = old.get(name)
            if not isinstance(prior, dict) or prior.get('digest') != c['digest'] or prior.get('file') != rel:
                raise Refused('Component ' + name + ' was marked unchanged but the published copy is missing.')
            if not name.startswith('db-') and prior.get('files') != len(c['paths']):
                raise Refused('Component ' + name + ' was marked unchanged but holds another number of files; nothing '
                              'was published.')
            pointer = _blob(repo, REPO_DIR, head, rel)
            match = POINTER.fullmatch(pointer)
            if not match:
                raise Refused('The published component ' + name + ' has no LFS pointer.')
            sizes[name] = int(match[2])
            reused[rel] = pointer
            continue
        payload[rel] = read_regular(staging / rel)
        sizes[name] = len(payload[rel])
        if c.get('sealed') != hashlib.sha256(payload[rel]).hexdigest() or c.get('bytes') != sizes[name]:
            raise Refused('Component ' + name + ' is not the file the encryption finished; nothing was published.')
    manifest_text = json.dumps(manifest_of(result, sizes, recipient_sha256), indent=2, sort_keys=True) + '\n'
    if secret_findings({'manifest.json': manifest_text.encode()}):
        raise Refused('manifest.json would carry credential-shaped text (a link target or a file name); nothing '
                      'was published.')
    # Said before anything is uploaded, so an interruption cannot lose it.
    echo('  Never copied: ' + str(len(result['excluded'])) + ' file(s) such as logins, pairings, caches and logs.')
    for line in flagged_lines(flagged, result.get('summary_flagged') is True):
        echo(line)
    commit = None
    try:
        with phase('write', 'unchanged'):
            if (REPO_DIR / 'readable').exists():
                shutil.rmtree(REPO_DIR / 'readable')
            for rel, data in readable.items():
                (REPO_DIR / 'readable' / rel).parent.mkdir(parents=True, exist_ok=True)
                (REPO_DIR / 'readable' / rel).write_bytes(data)
            (REPO_DIR / 'payload').mkdir(exist_ok=True)
            keep = {c['file'] for c in result['components'].values()}
            for p in (REPO_DIR / 'payload').iterdir():
                if 'payload/' + p.name not in keep:
                    p.unlink()
            for rel, data in payload.items():
                (REPO_DIR / rel).write_bytes(data)
            atomic(REPO_DIR / 'manifest.json', manifest_text, 0o644)
            atomic(REPO_DIR / 'RESTORE.md', RESTORE_TEXT, 0o644)
            atomic(REPO_DIR / '.gitattributes', LFS_PATTERN, 0o644)
            finished = finished_files()
            refuse_names(finished)
            refuse_findings(finished)
            if finished != dict({'readable/' + rel: data for rel, data in readable.items()},
                                **{'manifest.json': manifest_text.encode()}):
                raise Refused('The finished files are not what was checked; nothing was published.')
            git(repo, REPO_DIR, 'add', '-A')
            staged = git(repo, REPO_DIR, 'diff', '--cached', '--name-only', '--no-renames', '--diff-filter=d', '-z').stdout
            if set(filter(None, staged.split('\0'))) - set(finished) - set(payload) - set(reused) - {
                    'RESTORE.md', '.gitattributes'}:
                raise Refused('The commit would hold a file that was not checked; nothing was published.')
            for rel, pointer in reused.items():
                if git(repo, REPO_DIR, 'show', ':' + rel).stdout != pointer:
                    raise Refused('Reused component ' + rel + ' differs from the published LFS pointer.')
            if git(repo, REPO_DIR, 'diff', '--cached', '--quiet', check=False).returncode != 0:
                staged_sizes = {}
                for rel in payload:
                    text = git(repo, REPO_DIR, 'show', ':' + rel).stdout
                    m = POINTER.fullmatch(text)
                    if not m:
                        raise Refused('The encrypted component ' + rel + ' was not stored as an LFS pointer.')
                    if (m[1], int(m[2])) != (hashlib.sha256(payload[rel]).hexdigest(), len(payload[rel])):
                        raise Refused('The encrypted component ' + rel + ' was not stored as it was encrypted.')
                    staged_sizes[m[1]] = int(m[2])
                usage = require_lfs_headroom(repo, settings['lfs_cap_bytes'], staged_sizes)
                message = ('Preserve OM Hermes state ' + iso_now().strftime('%Y-%m-%d %H:%M UTC') + '\n\n'
                           + str(len(readable)) + ' readable files; ' + str(len(result['reconstructible_verified']))
                           + ' unmodified shipped files rebuilt from the releases, ' + str(len(result['stock_earlier_verified']))
                           + ' kept as earlier stock; ' + str(len(result['components']))
                           + ' encrypted components (' + str(len(payload)) + ' changed).\n'
                           'Written by omctl host hermes preserve apply.\n')
                git(repo, REPO_DIR, 'commit', '-q', '-F', '-', input=message)
                commit = git(repo, REPO_DIR, 'rev-parse', 'HEAD').stdout.strip()
    except BaseException:
        reset_checkout(repo, head)
        raise
    if commit is None:
        record({'result': 'no-change', 'commit': head, 'repo': repo, 'branch': branch,
                'flagged_files': len(flagged)})
        echo('✓ No change since the last preservation (' + str(head)[:12] + '); nothing was committed or pushed.')
        return 0
    deliver(repo, branch, commit, head, {'result': 'published', 'commit': commit, 'repo': repo,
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
    row = dict(row, branch=branch, **commit_facts(repo, commit))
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
            git(repo, REPO_DIR, 'fetch', '-q', 'origin', check=False)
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
    require_lfs_headroom(repo, cap, commit_objects(repo, local))
    echo('Reconciling unpublished preservation commit ' + local[:12] + ' ...')
    deliver(repo, branch, local, remote, {'result': 'published', 'commit': local, 'repo': repo, 'reconciled': True})


def readback(repo, commit, files=None):
    """A fresh clone at the exact commit, every LFS object fetched and its hash verified. With
    `files` (LFS pointer paths, OM Browser's), only those objects are fetched and verified."""
    tmp = pathlib.Path(tempfile.mkdtemp(prefix='readback-', dir=hp.PRESERVE))
    try:
        git(repo, tmp, 'clone', '-q', '--no-checkout', remote_url(repo), 'c', timeout=600)
        clone = tmp / 'c'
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


# ---------- restore ----------

NO_STATE = 'No preserved OM Hermes state exists yet.'
#: How far back along the branch recover looks for the newest valid preservation.
LOOKBACK = 200


def manifest_problem(manifest) -> str | None:
    """Why a parsed manifest.json is not one preserve apply writes, or None."""
    if not isinstance(manifest, dict):
        return 'manifest.json is not an object'
    version = manifest.get('schema_version')
    if version != 2:
        # Older preservations stay in the branch's history; recover walks past them like any other
        # unusable commit. Only a newer version stops it (a newer CE wrote it).
        newer = not (isinstance(version, int) and version < 2)
        return ('unknown' if newer else 'older') + ' schema_version ' + repr(version)[:20]
    for key in ('reconstructible', 'stock_earlier'):
        entries = manifest.get(key, [])
        if not isinstance(entries, list):
            return 'its ' + key + ' list is malformed'
        for e in entries:
            if (not isinstance(e, dict) or not hp.source_sub(e.get('source'), e.get('path'))
                    or e.get('source') not in SKILL_SOURCE_NAMES or not re.fullmatch(r'[0-9a-f]{64}', str(e.get('sha256', '')))):
                return 'a ' + key + ' entry is malformed'
    components = manifest.get('components')
    if not isinstance(components, dict) or not components:
        return 'it names no components'
    for name, c in components.items():
        if not isinstance(c, dict) or not str(c.get('file', '')).startswith('payload/') or not c.get('digest'):
            return 'component ' + str(name)[:40] + ' is malformed'
    if not isinstance(manifest.get('readable'), list):
        return 'its readable list is malformed'
    return None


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
    commit), gives None. Only a temporary blob-less clone is made, and removed again."""
    if remote_head(repo, branch) is None:
        return None
    base = hp.PRESERVE / 'lookup' / uuid.uuid4().hex[:12]
    base.mkdir(parents=True, mode=0o700)
    try:
        git(repo, base, 'clone', '-q', '--bare', '--filter=blob:none', '--single-branch', '--branch', branch,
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
        git(repo, base, 'clone', '-q', '--no-checkout', remote_url(repo), 'c', timeout=600)
        clone = base / 'c'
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
    echo('  Readable files       ' + str(len(manifest['readable'])))
    echo('  Rebuilt from release ' + str(len(manifest.get('reconstructible', []))) + ' unmodified shipped files'
         + (', and ' + str(len(manifest['stock_earlier'])) + ' earlier ones kept' if manifest.get('stock_earlier') else ''))
    for e in manifest.get('reconstructible', []):
        if e['source'] in hp.SOURCE_PLACE:
            echo('    rebuilt: ' + e['path'])
    if FLAGGED in manifest['components']:
        echo('  Encrypted for safety ' + str(manifest['components'][FLAGGED].get('files')) + ' files with text shaped like a '
             'credential')
    return when


def import_steps(revision='COMMIT', *, repo=None) -> str:
    return ('The recovery identity never comes to this machine (#62 §0.7). Decrypt on your workstation and import here:\n'
            '  1. sudo omctl host hermes restore --import-prepare     (a transport key; prints its recipient)\n'
            '  2. On your workstation: pwsh -NoProfile -File .\\machines\\windows\\Export-HermesRestore.ps1 -Revision ' + revision
            + ' -Recipient <that recipient> -Identity <your recovery identity file> -Out <folder>'
            + hp.restore_repository_option(repo)
            + '  3. Copy <folder> here, then: sudo omctl host hermes restore --import <folder> --target scratch apply\n'
            '  4. To replace the live state: steps 1 and 2 again, then the same import with --target live apply '
            '(RESTORE-HERMES).')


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
        odd = sorted(set(doc['files']) ^ set(want))
        raise Refused('The export does not hold exactly the components the revision names (' + ', '.join(odd[:3])
                      + '); nothing was imported.')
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


def scratch_root() -> pathlib.Path:
    return hp.PRESERVE / 'scratch'


def isolated(clone, base=None) -> tuple[list, dict]:
    """(props, env) of a state unit that sees the clone read-only, `base` read-write when given, never
    the live Hermes home, and no network."""
    props = hp.hardening() + ['BindReadOnlyPaths=' + str(clone), 'PrivateNetwork=yes']
    env = {'LANG': 'C.UTF-8', 'PATH': '/usr/bin', 'USER': hp.USER, 'LOGNAME': hp.USER, 'HOME': '/tmp'}
    if base is not None:
        props.append('BindPaths=' + str(base))
        env.update(HOME=str(base), CE_HERMES_SOURCE=str(base / 'home'))
    return props, env


def state_json(rc, out, err) -> dict:
    try:
        return json.loads(out.strip().splitlines()[-1]) if out.strip() else {'error': err.strip()[-300:]}
    except ValueError:
        return {'error': (err or out).strip()[-300:]}


def probe_summary(probe) -> str:
    return (str(probe['found']) + ' of ' + str(len(probe['probed'])) + ' sampled messages found by search ('
            + str(probe['searchable']) + ' searchable of ' + str(probe['messages']) + '); ' + str(probe['sessions'])
            + ' sessions, ' + str(probe['children']) + ' with a parent, lineage intact (depth ' + str(probe['max_depth']) + ')'
            + ('; index rebuilt in a scratch copy, as Hermes does at its next start' if probe.get('index') == 'rebuilt' else ''))


def check_lines(check) -> list[str]:
    """What restore-check proved, in plain words: counts only, never a message."""
    v = check.get('validated') or {}
    out = ['  Validated            ' + str(v.get('components', 0)) + ' components (' + str(v.get('files', 0)) + ' files) and '
           + str(v.get('readable', 0)) + ' readable files, exactly as the manifest recorded']
    probe = check.get('probe')
    out.append('  Search and lineage   ' + (probe_summary(probe) if probe else 'no session database in this revision'))
    return out + rebuild_lines(check.get('rebuild') or {})


def restored_lines(result) -> list[str]:
    out = []
    inert = result.get('inert') or {}
    if inert.get('moved'):
        jobs = inert.get('jobs')
        what = [(str(jobs) + ' cron job(s)' if jobs is not None else 'an unreadable cron/jobs.json')
                if 'cron/jobs.json' in inert['moved'] else None,
                'the cron delivery queue' if 'cron/deliveries.db' in inert['moved'] else None]
        out.append('  Kept as data only    ' + ' and '.join(w for w in what if w) + ', in ' + inert['folder']
                   + ': nothing restored runs or is sent. Re-create deliberately what you still want.')
    verified = result.get('verified') or {}
    if verified:
        out.append('  Read back            ' + str(verified.get('readable', 0)) + ' readable files at their digests and '
                   'modes' + ('; ' + probe_summary(verified['probe']) if verified.get('probe') else ''))
    return out


def restore_import(folder, target, do_apply, revision=None) -> int:
    """`restore --import DIR --target scratch|live`: a revision the owner decrypted on your workstation and
    re-encrypted to this machine's transport key. Root fetches the revision itself, fresh, and the
    import must decrypt to exactly what that manifest recorded (validate_plain), so the export can
    only ever carry the preserved state. `scratch` applies it to an isolated home; `live` is the
    ordinary restore apply (RESTORE-HERMES, rollback copy, Hermes paused). Once an apply has used the
    transport key to decrypt, the key is destroyed whatever follows; a preview keeps it."""
    import ce_hermes_update as upd
    if target not in ('scratch', 'live'):
        raise Refused('--target is scratch (an isolated scratch home) or live (replaces the live state).')
    settings = preserve_state_settings(refused_cls=Refused)
    repo = settings['state_repo']
    if upd.account() is None:
        raise Refused('OM Hermes is not installed; nothing to import into.')
    if not hp.DEPLOY_KEY.is_file():
        raise Refused('No preservation deploy key on this machine: run sudo omctl host hermes recover apply first.')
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
        rc, out, err = upd.as_hermes(['/usr/bin/python3', '-I', str(INSTALLED / 'bin/ce-assist-state'), 'restore-check',
                                      str(clone)], props=props, env=env, stdin=key['identity'] + '\n', timeout=1800)
        check = state_json(rc, out, err)
        if rc or check.get('error'):
            raise Refused('The export did not decrypt and validate: ' + str(check.get('error'))[:300] + '. Nothing was '
                          'imported.')
        echo('✓ Decrypted with the transport key and validated privately: ' + ', '.join(check['decrypted']))
        for line in check_lines(check):
            echo(line)
        if target == 'live':
            rc, out, _ = upd.as_hermes(['/usr/bin/du', '-sb', str(hp.HERMES_HOME)], timeout=120)
            echo('  Local state now      ' + (str(int(out.split()[0]) // 1024**2) + ' MiB' if rc == 0 and out.strip() else 'unknown')
                 + '; applying replaces it, including anything newer than ' + local_time(when) + '.')
        if not do_apply:
            echo('\nNo changes made. The transport key stays until an import apply uses it or it expires. Apply with: '
                 'sudo omctl host hermes restore --import ' + str(folder) + ' --target ' + target + ' apply')
            return 0
        if target == 'scratch':
            return import_scratch(clone, key['identity'], revision)
        from ce_manage import confirm
        confirm('Replace OM Hermes personal state with ' + revision[:12] + ' from the export ' + digest[:12] + '…? A local '
                'rollback copy is kept; credentials and pairing stay as they are and must be redone if missing.',
                'RESTORE-HERMES')
        return restore_apply(clone, key['identity'], ['BindReadOnlyPaths=' + str(clone), 'PrivateNetwork=yes'], revision)
    finally:
        key = None
        shutil.rmtree(clone.parent, ignore_errors=True)
        if do_apply and used:
            destroy_transport()
            echo('Destroyed the transport key: a further import needs --import-prepare and a new export.')


def import_scratch(clone, identity, revision) -> int:
    """The import applied to an isolated scratch home, by the same restore-apply as a live restore,
    in a unit that sees only the clone and the scratch folder: never the live home, no network,
    Hermes untouched. The probes run on the result there. It stays for inspection until the next
    scratch import replaces it."""
    import ce_hermes_update as upd
    root = scratch_root()
    if root.is_symlink():
        raise Refused(str(root) + ' is a link; inspect it. Nothing was imported.')
    for old in sorted(root.iterdir()) if root.is_dir() else []:
        shutil.rmtree(old)
        echo('Removed the earlier scratch import ' + str(old) + '.')
    base = root / uuid.uuid4().hex[:12]
    base.mkdir(parents=True, mode=0o700)
    os.chown(base, *upd.account())
    props, env = isolated(clone, base)
    rc, out, err = upd.as_hermes(['/usr/bin/python3', '-I', str(INSTALLED / 'bin/ce-assist-state'), 'restore-apply',
                                  str(clone), str(base / 'rollback')], props=props, env=env, stdin=identity + '\n',
                                 timeout=1800)
    result = state_json(rc, out, err)
    if rc or result.get('error'):
        with contextlib.suppress(OSError):
            record({'kind': 'import', 'target': 'scratch', 'result': 'failed', 'commit': revision, 'home': str(base / 'home')})
        raise Refused('The import into the scratch home failed: ' + str(result.get('error'))[:300] + '. What it reached '
                      'is kept in ' + str(base) + '; the live home and Hermes were not touched.')
    record({'kind': 'import', 'target': 'scratch', 'result': 'imported', 'commit': revision, 'home': str(base / 'home'),
            'jobs_inert': (result.get('inert') or {}).get('jobs'), 'probe': bool((result.get('verified') or {}).get('probe'))})
    echo('✓ Imported ' + revision[:12] + ' into the scratch home ' + str(base / 'home') + '.')
    for line in restored_lines(result) + rebuild_lines(result.get('rebuild') or {}):
        echo(line)
    echo('The live home and Hermes were not touched. To replace the live state, prepare and export again, then: '
         'sudo omctl host hermes restore --import <folder> --target live apply')
    return 0


def restore_options(ap):
    """The restore options, for ce_hermes.parser."""
    ap.add_argument('--import-prepare', action='store_true', dest='import_prepare')
    ap.add_argument('--import', dest='import_dir', metavar='DIR')
    ap.add_argument('--target', choices=('scratch', 'live'))
    return ap


def restore_dispatch(a, do_apply) -> int:
    """`host hermes restore`, by its options: --import-prepare; --import DIR --target scratch|live; or
    a REVISION alone, which previews and says how to import."""
    if a.import_prepare:
        if a.import_dir or a.target or a.revision:
            raise Refused('--import-prepare takes no REVISION, --import or --target.')
        return import_prepare()
    if a.import_dir:
        if not a.target:
            raise Refused('--import needs --target scratch (an isolated scratch home) or --target live (replaces the '
                          'live state).')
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
    import ce_hermes_update as upd
    settings = preserve_state_settings(refused_cls=Refused)
    repo = settings['state_repo']
    if upd.account() is None:
        raise Refused('The ce-hermes account does not exist yet: run the foundation on ' + DEV_HOST + ' (or sudo omctl host update '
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


RUNNING = ('active', 'activating', 'reloading')


def rebuild_lines(plan) -> list[str]:
    """What the installed releases will rebuild, in plain words; an exact rebuild says nothing."""
    out = []
    if plan.get('newer'):
        skills = plan.get('newer_skills') or []
        out.append('  ! ' + str(len(plan['newer'])) + ' unmodified Hermes skill files come from the installed release, '
                   'which ships another version of them, in ' + str(len(skills)) + ' skill(s): '
                   + ', '.join(skills[:5]) + (', ...' if len(skills) > 5 else '') + '. Hermes treats those skills as '
                   'yours. To follow the bundled version again (this replaces any edit of yours in that skill): '
                   'omctl host hermes chat -- skills reset NAME --restore')
    if plan.get('missing'):
        out.append('  ! ' + str(len(plan['missing'])) + ' unmodified files are no longer shipped by the installed '
                   'releases and are not restored (such as ' + plan['missing'][0] + ').')
    return out


def admin_store():
    """The administrator's store (a seam for tests)."""
    import ce_admin_store
    return ce_admin_store.Store()


def bump_admin_epoch(revision):
    """A set-up administrator moves its epoch before a restore replaces anything, so no work requested
    against the state being replaced starts afterwards. Returns the new epoch, or None when the
    administrator is not set up (a 3.x store not yet migrated counts as set up)."""
    import ce_admin_store
    store = admin_store()
    try:
        state = store.state()
        if not (state.get('setup') or state.get('activation')):
            return None
        return store.bump_epoch(by='omctl host hermes restore', reason='restore of ' + str(revision)[:12])['epoch']
    except (OSError, ValueError, KeyError, ce_admin_store.StoreError) as e:
        raise Refused('The administrator epoch could not be moved (' + type(e).__name__ + '); nothing was restored.') from None


def restore_apply(clone, identity, props, revision=None) -> int:
    import ce_hermes_update as upd
    with upd.management():
        if upd.chats():
            raise Refused('A Hermes chat is open; end it before restoring.')
        epoch = bump_admin_epoch(revision)
        if epoch is not None:
            echo('Moved the administrator epoch to ' + str(epoch) + ': nothing requested before the restore starts.')
        was_active = upd.running()['state'] in RUNNING
        try:
            code = _restore_apply(clone, identity, props, was_active)
        except BaseException as e:
            # The hold outlives this process: status and host check read it instead of an outage.
            # Recorded first, so a disable that fails or times out still leaves it.
            with contextlib.suppress(OSError):
                record({'kind': 'restore', 'result': 'held', 'commit': revision,
                        'reason': type(e).__name__, 'rollback': 'see ' + str(hp.PRESERVE / 'restore-rollback')})
            # Once the home is being replaced, whatever stopped it (a refusal, a timeout, an
            # interrupt) must not let a half-replaced or unpaused home start at the next boot.
            run(['systemctl', 'disable', hp.UNIT], check=False, timeout=60)
            raise
        record(dict({'kind': 'restore', 'result': 'restored', 'commit': revision}, **({'epoch': epoch} if epoch else {})))
        return code


def _restore_apply(clone, identity, props, was_active) -> int:
    import ce_hermes_update as upd
    if was_active:
        run(['systemctl', 'stop', hp.UNIT], timeout=120)
    rollback = hp.PRESERVE / 'restore-rollback' / uuid.uuid4().hex[:12]
    rollback.mkdir(parents=True, mode=0o700)
    os.chown(rollback, *upd.account())
    rc, out, err = upd.as_hermes(['/usr/bin/python3', '-I', str(INSTALLED / 'bin/ce-assist-state'), 'restore-apply',
                                  str(clone), str(rollback)], extra=props + ['BindPaths=' + str(rollback)],
                                 stdin=identity + '\n', timeout=1800)
    result = state_json(rc, out, err)
    if rc or result.get('error'):
        # A half-replaced home must not come back at the next boot on its own.
        run(['systemctl', 'disable', hp.UNIT], check=False, timeout=60)
        raise Refused('Restore failed: ' + str(result.get('error'))[:300] + '. The previous state is kept in '
                      + str(rollback) + '; Hermes is stopped and disabled for inspection.')
    # Schedules, queues and new turns stay held: nothing restored may replay an old action.
    rc, out, err = upd.as_hermes(hp.guarded(hp.CURRENT, [hp.CURRENT / 'venv/bin/hermes', 'pause']), timeout=60,
                                 extra=['PrivateNetwork=yes'])
    if rc:
        run(['systemctl', 'disable', hp.UNIT], check=False, timeout=60)
        raise Refused('The state was restored but hermes pause failed (' + (err or out).strip()[-200:] + '); Hermes '
                      'stays stopped and disabled so nothing replays. Pause it inside chat, then start it.')
    if was_active:
        run(['systemctl', 'start', hp.UNIT], timeout=120)
    echo('✓ Restored. Previous local state kept in ' + str(rollback) + '. Hermes is paused: schedules and new '
         'Telegram turns wait until you run hermes resume inside chat. Sign in again if needed: '
         'omctl host hermes chat -- auth add openai-codex')
    for line in restored_lines(result):
        echo(line)
    return 0
