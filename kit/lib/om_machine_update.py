"""Owner-approved machine maintenance after verified kit promotion, in two parts.

`system` is the Arch transaction and the developer tools. Orca keeps running through it:
new sessions resolve the updated owner tools without a service stop. `orca` is
the Orca release itself, and it is the only part that ends live sessions, behind one
DRAINED. A run selects either part or both; the selection is one frozen set, carried
unchanged from the command line to the record.

The machine lock describes the installed result. Maintenance never writes the Git
checkout: after every live version check succeeds, the verified versions that differ from
the installed release's reviewed pins become one root-owned candidate under VAR, for the
tools the selected parts touched. Pin publication is disabled until pull request support is available. Later maintenance refreshes its own scope; installed
releases retire carried observations.
"""
from __future__ import annotations

import contextlib
import json
import pathlib
import hashlib
import copy
import os
import re
import shlex
import signal
import subprocess
import stat
import time

from om_core import (DEV_HOST, HOME, ORCA_UNIT, REBOOT_HINT, VAR, as_owner, atomic, capture, env_values, inspectable, iso_now,
                     reboot_pending, run, uidgid, update_bytes, update_progress)
from om_inventory import pin_value
from om_manage import authorize, confirm
from omctl.style import echo

LOCK = VAR / 'toolchain-lock.json'
PENDING = VAR / 'pending-toolchain-release.json'
STATE = VAR / 'machine-update-status.json'
CLAUDE_SCRATCH = pathlib.Path('/tmp/om-claude')
NPM = ('pnpm', '@openai/codex', 'vercel', 'neonctl')
# The only dependencies whose install scripts run. npm 12 refuses --allow-scripts on a project
# install, so the policy lives in the manifest; the lock's integrity hashes fix their versions.
NPM_ALLOWED_SCRIPTS = ('esbuild', 'pnpm')
DOWNLOAD_STALL_SECONDS = 30
# npm 12 passes fetch-timeout to its HTTP agent as the socket idle timeout (milliseconds).
NPM_FETCH_TIMEOUT = f'--fetch-timeout={DOWNLOAD_STALL_SECONDS * 1000}'
EXACT = re.compile(r'\d+\.\d+\.\d+(?:\.[0-9]+)?\Z')

# The two parts a maintenance run can select. A scope is a frozenset of these.
SYSTEM, ORCA = 'system', 'orca'
ALL = frozenset({SYSTEM, ORCA})
#: The tools `--only` can update on their own, and the npm package each npm tool is. OM Hermes is the one that
#: is not a developer tool in the owner's home: it runs from /opt/om-hermes as its own account.
NPM_NAMES = {'pnpm': 'pnpm', 'codex': '@openai/codex', 'vercel': 'vercel',
             'neonctl': 'neonctl'}
ONLY_TOOLS = ('claude', 'junie', 'agy', *NPM_NAMES, 'oh-my-zsh', 'hermes')


def only_tools(text) -> frozenset:
    """`--only codex,claude` as a set of known tool names; anything else is refused."""
    names = frozenset(part.strip() for part in str(text or '').split(',') if part.strip())
    if 'copilot' in names:
        from om_retired import retirement_message
        raise ValueError(retirement_message())
    unknown = sorted(names - set(ONLY_TOOLS))
    if not names or unknown:
        raise ValueError('--only takes tool names from: ' + ', '.join(ONLY_TOOLS)
                         + ('; not ' + ', '.join(unknown) if unknown else ''))
    return names


def installed_npm_lock() -> str:
    """The lock of the npm tool tree CE installed last, the starting point of an `--only` resolution."""
    try:
        text = (NPM_TREES / 'current/package-lock.json').read_text()
        json.loads(text)
    except (OSError, ValueError):
        raise ValueError('The installed npm tool lock cannot be read; update every tool with --system instead.') from None
    return text


def installed_npm() -> dict:
    """The npm tool versions CE installed last: the manifest of the current tool tree."""
    try:
        deps = json.loads((NPM_TREES / 'current/package.json').read_text())['dependencies']
    except (OSError, ValueError, KeyError, TypeError):
        deps = None
    if not isinstance(deps, dict) or set(deps) != set(NPM):
        raise ValueError('The installed npm tool tree cannot be read; update every tool with --system instead.')
    return deps


def running_npm() -> dict:
    """{package: version} each npm tool's launcher runs now, read from its files. An `--only` run keeps
    every tool nobody named at exactly this version, wherever it was installed from; one that cannot be
    read refuses the run rather than guessing."""
    import om_toolchain
    found = {}
    for name, package in NPM_NAMES.items():
        seen = om_toolchain.observe(name)
        version = seen.get('value')
        if seen.get('state') != 'present' or not isinstance(version, str) or not EXACT.fullmatch(version):
            raise ValueError('The running ' + name + ' version cannot be read ('
                             + str(seen.get('reason') or seen.get('state'))[:120] + '); name it in --only too, '
                             'or update every tool with --system.')
        found[package] = version
    return found


def npm_outside_lock() -> set:
    """npm tools whose launcher runs a package outside CE's current locked tree: an --only run relinks
    them into the lock even at the same version, and the plan says so (launcher targets, not versions,
    decide it). One whose launcher or tree cannot be resolved counts as outside, so it is disclosed."""
    import om_toolchain
    try:
        tree = (NPM_TREES / 'current').resolve(strict=True)
    except OSError:
        tree = None
    outside = set()
    for name in NPM_NAMES:
        target, _ = om_toolchain._entry(om_toolchain.LAUNCHERS[name])
        if tree is None or target is None or not target.is_relative_to(tree):
            outside.add(name)
    return outside


def npm_tree_problem() -> str | None:
    """Why CE's current npm tool tree is not a complete locked install of every npm tool, or None when it is.
    An --only run of an npm tool rebuilds such a tree from a fresh lock (the plan's `repair`), so the pins
    refusal it names as the remedy really clears; a version or provenance difference is a relock instead."""
    tree = NPM_TREES / 'current'
    try:
        tree = tree.resolve(strict=True)
    except OSError:
        return 'there is no current npm tool tree'
    if not (tree / '.ce-complete').is_file():
        return 'its installation never completed'
    try:
        manifest, lock = (tree / 'package.json').read_text(), (tree / 'package-lock.json').read_text()
        deps = json.loads(manifest)['dependencies']
    except (OSError, ValueError, KeyError, TypeError):
        return 'its manifest or lock cannot be read'
    if not isinstance(deps, dict) or set(deps) != set(NPM) or manifest != npm_manifest(deps):
        return 'its manifest is not OS\'s manifest for every npm tool'
    try:
        _lock_top(lock, deps)
    except ValueError as error:
        return 'its lock does not record its manifest (' + str(error)[:120] + ')'
    return None


def base_npm_lock(resolved):
    """Where an npm lock resolution starts: an --only run from the installed lock, so packages nobody named keep
    their exact dependency tree; a full run, or a repair of an incomplete tree, from nothing."""
    return installed_npm_lock() if resolved.get('only') and not resolved.get('repair') else None


#: Tools an --only run reads before installing and holds unchanged afterwards, unless it named them.
SNAPSHOT_TOOLS = ('claude', 'junie', 'agy', 'oh-my-zsh', 'node', *NPM_NAMES)


def tool_identities(names) -> dict:
    """{tool: {state, value, reason}} read from files alone, nothing executed: what identifies an installation."""
    import om_toolchain
    out = {}
    for name in names:
        seen = om_toolchain.observe(name)
        out[name] = {'state': seen.get('state'), 'value': seen.get('value'), 'reason': str(seen.get('reason') or '')[:160]}
    return out


def tool_snapshot(only=()) -> dict:
    """{tool: version, or None when proven absent} of every developer tool an --only run did not name, read before
    it installs anything; verification holds each one to it (SEAL #97 R10). A tool that cannot be read refuses
    the run before any change: what cannot be read cannot be held unchanged."""
    found = tool_identities([name for name in SNAPSHOT_TOOLS if name not in set(only or ())])
    unreadable = sorted(name for name, o in found.items() if o['state'] not in ('present', 'missing'))
    if unreadable:
        named = [name for name in unreadable if name in ONLY_TOOLS]
        raise ValueError(', '.join(name + ' (' + found[name]['reason'][:80] + ')' for name in unreadable)
                         + ' cannot be read before the run, so it could not be held unchanged; nothing was changed.'
                         + (' Name ' + ', '.join(named) + ' in --only too, or repair it first.' if named else ''))
    return {name: o['value'] if o['state'] == 'present' else None for name, o in found.items()}


class DiscoveryError(ValueError):
    """Version or lock discovery failed: nothing was installed because of it."""


RESTART_ORCA = 'sudo omctl host orca restart apply'


def scope_name(scope) -> str | None:
    """The one word a scope is recorded and shown as: system, orca, all, or None."""
    scope = frozenset(scope or ())
    if scope == ALL:
        return 'all'
    return next(iter(scope)) if scope else None


def for_role(scope, role) -> frozenset:
    """Edge has no Orca: its maintenance is the Arch transaction alone."""
    scope = frozenset(scope or ())
    return scope & {SYSTEM} if role != 'dev' else scope


def _command(argv, timeout=30):
    rc, out = capture(as_owner(argv), timeout=timeout)
    if rc:
        raise ValueError('Cannot resolve latest version with ' + argv[0] + ': ' + out[:180])
    return out.strip()


def latest_npm(packages=NPM):
    """{package: latest version} for these packages only: a lookup that fails for a tool nobody named
    never blocks or changes an update of another."""
    found = {}
    for package in packages:
        value = _command(['/usr/bin/npm', 'view', package, 'dist-tags.latest', '--json', NPM_FETCH_TIMEOUT], timeout=30)
        try:
            version = json.loads(value)
        except ValueError:
            raise ValueError('Cannot parse npm latest version for ' + package) from None
        if isinstance(version, list) and len(version) == 1:
            version = version[0]
        if not isinstance(version, str) or not EXACT.fullmatch(version):
            raise ValueError('Invalid npm latest version for ' + package)
        found[package] = version
    return found


def latest_omz(repo):
    out = _command(['/usr/bin/git', 'ls-remote', repo, 'HEAD'], timeout=30)
    commit = out.split()[0] if out else ''
    if not re.fullmatch(r'[0-9a-f]{40}', commit):
        raise ValueError('Cannot resolve an exact Oh My Zsh commit.')
    return commit


CLAUDE_RELEASES = 'https://downloads.claude.ai/claude-code-releases'
JUNIE_UPDATE_INFO = 'https://raw.githubusercontent.com/jetbrains-junie/junie/main/update-info.jsonl'
AGY_MANIFEST = 'https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests/linux_amd64.json'
AGY_URL_PREFIX = 'https://storage.googleapis.com/antigravity-public/antigravity-cli/'
AGY_URL_RE = re.compile(re.escape(AGY_URL_PREFIX) + r'(?!.*\.\.)[A-Za-z0-9][A-Za-z0-9._-]*/linux-x64/cli_linux_x64\.tar\.gz\Z')
AGY_TARBALL_LIMIT = 256 * 1024 * 1024
AGY_BINARY_LIMIT = 512 * 1024 * 1024
PLATFORMS = {'claude': 'linux-x64', 'junie': 'linux-amd64'}


def fetch(url, limit=8 * 1024**2) -> bytes:
    import urllib.request
    request = urllib.request.Request(url, headers={'User-Agent': 'omctl'})
    with urllib.request.urlopen(request, timeout=30) as r:
        raw = r.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('Upstream answer is too large: ' + url)
    return raw


def claude_digest(version) -> str:
    """The sha256 Anthropic publishes for this exact Claude version's linux-x64 binary."""
    if not EXACT.fullmatch(str(version)):
        raise ValueError('Claude version must be exact: ' + repr(version))
    data = json.loads(fetch(CLAUDE_RELEASES + '/' + version + '/manifest.json'))
    value = str((data.get('platforms') or {}).get(PLATFORMS['claude'], {}).get('checksum', ''))
    if not re.fullmatch(r'[0-9a-f]{64}', value):
        raise ValueError('No published linux-x64 checksum for Claude ' + version + '.')
    return value


def claude_latest() -> dict:
    version = fetch(CLAUDE_RELEASES + '/latest', 256).decode(errors='replace').strip()
    if not EXACT.fullmatch(version):
        raise ValueError('Cannot resolve an exact latest Claude version.')
    return {'version': version, 'sha256': claude_digest(version)}


def junie_published(build=None) -> dict:
    """A Junie build's linux-amd64 release zip and sha256 as JetBrains lists them (newest if None)."""
    from om_toolchain import version_key
    rows = []
    for line in fetch(JUNIE_UPDATE_INFO).decode(errors='replace').splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get('platform') == PLATFORMS['junie'] and \
                re.fullmatch(r'\d+(?:\.\d+)+', str(row.get('version'))) and re.fullmatch(r'[0-9a-f]{64}', str(row.get('sha256'))):
            rows.append(row)
    if build is not None:
        rows = [r for r in rows if r['version'] == build]
    if not rows:
        raise ValueError('JetBrains lists no linux-amd64 Junie ' + (build or 'release') + '.')
    best = max(rows, key=lambda r: version_key(r['version']))
    return {'version': best['version'], 'sha256': best['sha256']}


def agy_published() -> dict:
    """The linux-x64 Antigravity CLI release from Google's official manifest."""
    data = json.loads(fetch(AGY_MANIFEST, limit=65536).decode('utf-8'))
    if not isinstance(data, dict):
        raise ValueError('Antigravity CLI release manifest is malformed.')
    version = data.get('version')
    url = data.get('url')
    sha512 = data.get('sha512')
    if not isinstance(version, str) or not EXACT.fullmatch(version):
        raise ValueError('Antigravity CLI manifest version must be exact: ' + repr(version))
    if not isinstance(url, str) or not AGY_URL_RE.fullmatch(url):
        raise ValueError('Antigravity CLI manifest url is not an official linux-x64 tarball: ' + repr(url))
    if not isinstance(sha512, str) or not re.fullmatch(r'[0-9a-f]{128}', sha512):
        raise ValueError('Antigravity CLI manifest sha512 is malformed.')
    return {'version': version, 'url': url, 'sha512': sha512}


def plan(kit, role, strict=True, scope=ALL, only=None):
    """What the selected parts would install, looked up upstream.

    Each part is looked up on its own, so a part that cannot be resolved fails only
    itself: a blocked Orca update never hides the tool versions the system part would
    install, and a system-only plan never asks Orca anything. With `strict`, any failure
    in a selected part raises; without it the failure is recorded in `blocked` and the
    plan still reports everything else.

    Staged Orca policy does not block the Orca lookup when the run would activate it
    itself, which every run with the Orca part does before the Orca updater starts.
    """
    from om_maintenance_inputs import INPUT_ENV, load
    only = frozenset(only) if only else None
    if only and (role != 'dev' or set(scope) != {SYSTEM} or only - set(ONLY_TOOLS)):
        raise ValueError('--only updates named developer tools on dev, with no Orca part.')
    if os.environ.get(INPUT_ENV):
        if role != 'dev' or set(scope) != {SYSTEM}:
            raise ValueError('Approved maintenance is system-only on dev.')
        approved = copy.deepcopy(load(os.environ[INPUT_ENV])['resolved'])
        if sorted(only or ()) != sorted(approved.get('only') or ()):
            raise ValueError('The approved maintenance names other tools; plan and approve again.')
        return approved
    import om_install
    scope = for_role(scope, role)
    package_names = om_install.packages_for(role)
    result = {'role': role, 'scope': sorted(scope), 'tools': {}, 'blocked': {}}
    if SYSTEM in scope and only:
        # Named tools only: no Arch transaction, no Hermes unless named, every other tool as it is.
        result.update(arch_transaction=None, packages=[], only=sorted(only))
    elif SYSTEM in scope:
        result['arch_transaction'] = 'pacman -Syu --needed'
        result['packages'] = package_names
    else:
        result['arch_transaction'] = None
        result['packages'] = []
    if role != 'dev':
        return result
    if SYSTEM in scope:
        pin = json.loads((kit / 'templates/toolchain.json').read_text())
        want = lambda name: not only or name in only      # noqa: E731
        try:
            if want('claude'):
                claude = claude_latest()
                result['tools'].update(claude=claude['version'], claude_sha256=claude['sha256'])
            if want('agy'):
                if only and pin.get('agy_sha256') and (pinned_agy_problem(pin) or legacy_agy_version() == pin['agy']):
                    result['tools'].update({key: pin[key] for key in ('agy', 'agy_url', 'agy_sha512', 'agy_sha256')})
                else:
                    agy = agy_published()
                    result['tools'].update(agy=agy['version'], agy_url=agy['url'], agy_sha512=agy['sha512'])
            if not only:
                result['tools']['npm'] = latest_npm()
            elif only & set(NPM_NAMES):
                # One lock holds every npm tool: the named ones at their latest (looked up for them alone),
                # every other one exactly as it runs now, so naming one tool never moves another. One that
                # runs from outside CE's lock moves into it at that same version, and the plan says so.
                latest = latest_npm([package for name, package in NPM_NAMES.items() if name in only])
                running, problem = running_npm(), npm_tree_problem()
                tree = installed_npm() if problem is None else {}
                result['tools']['npm'] = {package: latest[package] if name in only else running[package]
                                          for name, package in NPM_NAMES.items()}
                outside = npm_outside_lock()
                # An incomplete tree is rebuilt from a fresh lock: every tool nobody named moves into it.
                result['relocked'] = {name: running[package] for name, package in NPM_NAMES.items()
                                      if name not in only and (problem is not None or tree.get(package) != running[package]
                                                               or name in outside)}
                # A named tool already at its newest that runs from outside CE's lock still moves into it: naming it
                # is the remedy `update pins` gives, so it is never "already the newest, nothing changed".
                result['relinked'] = sorted(name for name, package in NPM_NAMES.items()
                                            if name in only and name in outside and latest[package] == running[package])
                if problem is not None:
                    result['repair'] = ('OS\'s npm tool tree is incomplete: ' + problem)[:200]
            if want('oh-my-zsh'):
                result['tools']['oh_my_zsh'] = latest_omz(pin['oh_my_zsh']['repo'])
        except (OSError, ValueError, KeyError, TypeError) as error:
            if strict:
                raise
            result['blocked'][SYSTEM] = 'NOT_TESTED: ' + str(error)[:160]
        if not only or 'hermes' in only:
            # In a full run Hermes is optional: its lookup failing is reported beside the plan and never
            # blocks the Arch transaction or the other tools. Named, it is what the run is for, so a Hermes
            # that cannot be planned (blocked, or nothing to update from) blocks it like any named tool.
            result['hermes'] = hermes_plan(pin)
            if result['hermes'].get('action') == 'update':
                result['tools']['hermes'] = result['hermes']['pin']['tag']
            elif only and result['hermes'].get('action') != 'current':
                problem = 'Hermes: ' + str(result['hermes'].get('detail'))[:160]
                if strict:
                    raise ValueError(problem)
                result['blocked'][SYSTEM] = '; '.join(filter(None, (result['blocked'].get(SYSTEM), 'NOT_TESTED: ' + problem)))
    if ORCA in scope:
        try:
            import om_orca_update
            orca = om_orca_update.plan(allow_pending=True)
            if orca.get('action') == 'blocked':
                raise ValueError('Orca latest update blocked: ' + str(orca.get('detail')))
            result['tools']['orca'] = orca['latest']['version']
        except (OSError, ValueError, KeyError, TypeError) as error:
            if strict:
                raise
            result['blocked'][ORCA] = str(error)[:200]
    return result


def hermes_plan(pin):
    try:
        import om_hermes_paths, om_hermes_update
        return om_hermes_update.plan_system(om_hermes_paths.pin_of(pin))
    except (ImportError, OSError, ValueError) as error:
        return {'action': 'blocked', 'detail': 'Hermes not inspectable: ' + str(error)[:160]}


def pin_display(value) -> str:
    """Atomic source pins show their version/tag and commit, not a raw dictionary."""
    if isinstance(value, dict) and 'tag' in value and 'commit' in value:
        return str(value['tag']) + ' (' + str(value['commit'])[:12] + ')'
    if isinstance(value, dict) and 'version' in value and 'commit' in value:
        return str(value['version']) + ' (' + str(value['commit'])[:12] + ')'
    return str(value)


def resolved_for(resolved, scope) -> bool:
    """Whether a plan carries every version the selected parts need to apply.

    Edge installs no tools, so its plan is complete once it names the packages."""
    tools = (resolved or {}).get('tools', {})
    if not resolved or resolved.get('blocked'):
        return False
    if resolved.get('role', 'dev') != 'dev':
        return 'packages' in resolved
    only = set(resolved.get('only') or ())
    if SYSTEM in scope and only:
        needed = ((('npm',) if only & set(NPM_NAMES) else ()) + (('oh_my_zsh',) if 'oh-my-zsh' in only else ())
                  + tuple(name for name in ('claude', 'agy') if name in only))
        if 'hermes' in only and (resolved.get('hermes') or {}).get('action') not in ('current', 'update'):
            return False
    else:
        needed = (('npm', 'oh_my_zsh') if SYSTEM in scope else ())
    needed += (('orca',) if ORCA in scope else ())
    return all(k in tools for k in needed)


NPM_ROOT = HOME / '.npm-global'
NPM_TREES = NPM_ROOT / 'ce-tools'
NPM_TOOLS = pathlib.Path('templates/npm-tools')


def file_sha256(path) -> str:
    with open(path, 'rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def package_state():
    import om_core as c
    rc, config = c.capture(['pacman-conf'], timeout=30)
    if rc:
        raise ValueError('pacman configuration cannot be resolved.')
    rc, local = c.capture(['pacman', '-Q'], timeout=60)
    if rc:
        raise ValueError('Installed packages cannot be read.')
    return {'config': hashlib.sha256(config.encode()).hexdigest(),
            'installed': hashlib.sha256('\n'.join(sorted(local.splitlines())).encode()).hexdigest()}


def package_inputs(packages, *, dbpath=None):
    import om_core as c
    from om_maintenance_inputs import SYNC_DB
    state = package_state()
    dbs = sorted((pathlib.Path(dbpath) / 'sync' if dbpath is not None else SYNC_DB).glob('*.db'))
    if not dbs:
        raise ValueError('There is no synced package database to approve.')
    argv = ['pacman', '-Sup', '--needed', '--print-format', '%n\t%v\t%h']
    if dbpath is not None:
        argv += ['--dbpath', str(dbpath)]
    rc, text = c.capture([*argv, *packages], timeout=60)
    if rc:
        raise ValueError('The exact package transaction cannot be read.')
    rows = []
    for line in text.splitlines():
        fields = line.split('\t')
        if len(fields) != 3 or not re.fullmatch(r'[0-9a-f]{64}', fields[2]):
            raise ValueError('The package transaction lacks exact names, versions or artifact digests.')
        rows.append(fields)
    return {**state, 'sync': {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in dbs},
            'transaction': sorted(rows)}



def approved_pacman(kit, resolved):
    from om_maintenance_inputs import INPUT_ENV, prepare_hook
    if not os.environ.get(INPUT_ENV):
        from om_manage import pacman_answers
        return ['pacman', '-Syu', '--needed', *pacman_answers(), *resolved['packages']]
    hooks = prepare_hook(kit, resolved)
    from om_maintenance_inputs import load, snapshot_path
    selected = load(os.environ[INPUT_ENV])
    if (selected.get('packages') or {}).get('snapshot'):
        snapshot_path(selected['packages']['snapshot'])
        return ['unshare', '--mount', '--propagation', 'private', '/usr/bin/python3', '-I',
                str(pathlib.Path(__file__).with_name('om_maintenance_inputs.py')),
                'transact', os.environ[INPUT_ENV], str(kit), str(hooks)]
    return pacman_transaction(resolved, hooks)


def pacman_transaction(resolved, hooks):
    return ['pacman', '-Su', '--needed', '--noconfirm', '--hookdir', str(hooks), *resolved['packages']]


@contextlib.contextmanager
def _claude_scratch():
    """Reclaim the one Claude staging directory under OS's protected temporary directory."""
    import fcntl
    import shutil
    parent = CLAUDE_SCRATCH
    parent.mkdir(mode=0o711, exist_ok=True)
    guard = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(guard)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & ~0o711:
            raise ValueError('Claude installer scratch directory is unsafe: ' + str(parent))
        try:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('Another Claude installation still holds its staging directory.') from None
        os.fchmod(guard, 0o711)
        folder = parent / 'om-installer-claude'
        try:
            shutil.rmtree(folder.name, dir_fd=guard)
        except FileNotFoundError:
            pass
        # Keep the lock in the installer too, in case its Python caller dies first.
        yield folder, guard
    finally:
        os.close(guard)


def _owned_dir(path, mode=None):
    """The folder, owned by the owner, and so is every folder this creates on the way to it (a fresh
    rebuild left ~/.cache/pnpm root-owned around the store). With `mode`, the folder itself gets that
    mode, through the same descriptor.

    This runs as root on paths inside trees workers can write (~/.cache/pnpm, ~/.local/share/pnpm),
    while they run. Each component is therefore opened as a directory without following links,
    folders are created relative to the open parent, and ownership changes only through the open
    descriptor: a planted link fails the run instead of handing its target to the owner."""
    path = pathlib.Path(os.path.abspath(path))
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    owner = uidgid()
    fd = os.open('/', flags)
    try:
        parts = path.parts[1:]
        for i, part in enumerate(parts):
            here = str(pathlib.Path(*path.parts[:i + 2]))
            created = False
            try:
                os.mkdir(part, 0o755, dir_fd=fd)
                created = True
            except FileExistsError:
                pass
            try:
                child = os.open(part, flags, dir_fd=fd)
            except OSError as error:
                raise ValueError(here + ' is a link or not a folder (' + error.strerror + '); replace it with a real '
                                 'folder, then run this again. Nothing was changed through it.') from error
            os.close(fd)
            fd = child
            st = os.fstat(fd)
            if created:
                # What was opened must be what was just made: a worker can rename another folder
                # from the same parent onto the name between mkdir and open.
                if st.st_uid != os.geteuid() or os.listdir(fd):
                    raise ValueError(here + ' changed while it was being created; nothing was handed over.')
                os.fchown(fd, *owner)
            elif i == len(parts) - 1:
                # The owner's own folder, or an empty one root left behind (an interrupted run); a root
                # folder with contents could have been renamed here from the same parent: it stays root's.
                if not (st.st_uid == owner[0] or (st.st_uid == os.geteuid() and not os.listdir(fd))):
                    raise ValueError(here + ' belongs to another account or is not empty; nothing was handed over. '
                                     'Move it aside, then run this again.')
                os.fchown(fd, *owner)
        if mode is not None:
            os.fchmod(fd, mode)
    finally:
        os.close(fd)


def npm_manifest(packages) -> str:
    return json.dumps({'name': 'om-npm-tools', 'private': True, 'dependencies': dict(sorted(packages.items())),
                       'allowScripts': {name: True for name in NPM_ALLOWED_SCRIPTS}}, indent=2) + '\n'


def reviewed_npm(kit) -> tuple[str, str]:
    """The reviewed npm tool set: its manifest and the lock every transitive dependency comes from."""
    base = kit / NPM_TOOLS
    return (base / 'package.json').read_text(), (base / 'package-lock.json').read_text()


def resolve_npm_lock(packages, base_lock=None) -> tuple[str, str]:
    """An exact lock for these top-level versions. Resolution happens only here, during
    authorized maintenance; a replay installs a lock and never resolves one. With `base_lock` (an `--only` run),
    npm starts from the installed lock, so packages nobody named keep their exact dependency tree."""
    import shutil, tempfile
    stage = pathlib.Path(tempfile.mkdtemp(prefix='om-npm-lock-'))
    try:
        os.chown(stage, *uidgid())
        manifest = npm_manifest(packages)
        (stage / 'package.json').write_text(manifest)
        os.chown(stage / 'package.json', *uidgid())
        if base_lock is not None:
            (stage / 'package-lock.json').write_text(base_lock)
            os.chown(stage / 'package-lock.json', *uidgid())
        try:
            run(as_owner(['/usr/bin/npm', '--prefix', str(stage), 'install', '--package-lock-only', '--ignore-scripts',
                          '--loglevel=error', '--no-audit', '--no-fund', NPM_FETCH_TIMEOUT]), timeout=600)
        except subprocess.CalledProcessError as error:
            sig = -error.returncode if error.returncode < 0 else (
                error.returncode - 128 if 128 < error.returncode <= 192 else None)
            if sig is not None:
                try:
                    name = signal.Signals(sig).name
                except ValueError:
                    name = 'signal ' + str(sig)
                raise ValueError(f'npm was killed by {name} while resolving the npm lock.') from None
            raise
        return manifest, (stage / 'package-lock.json').read_text()
    finally:
        shutil.rmtree(stage, ignore_errors=True)


NPM_REGISTRY = 'https://registry.npmjs.org/'
_NPM_NAME = r'(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*'      # never . or .., never a leading dot
LOCK_PATH = re.compile(r'node_modules/' + _NPM_NAME + r'(?:/node_modules/' + _NPM_NAME + r')*\Z')
NPM_PACKAGE = re.compile(_NPM_NAME + r'\Z')
LOCK_VERSION = re.compile(r'\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?\Z')
SRI = re.compile(r'sha512-[A-Za-z0-9+/]{86}==\Z')


def _lock_top(text, packages) -> dict:
    """The lock as a v3 npm lock whose root and top-level records name exactly `packages`."""
    try:
        lock = json.loads(text)
    except (TypeError, ValueError):
        raise ValueError('it is not JSON') from None
    records = lock.get('packages') if isinstance(lock, dict) else None
    if not isinstance(lock, dict) or set(lock) - {'name', 'version', 'lockfileVersion', 'requires', 'packages'} \
            or lock.get('lockfileVersion') != 3 or not isinstance(records, dict) or not records:
        raise ValueError('it is not a version 3 npm lock with package records')
    root = records.get('')
    if not isinstance(root, dict) or set(root) - {'name', 'version', 'dependencies'} \
            or root.get('dependencies') != dict(packages):
        raise ValueError('its root does not depend on exactly the selected versions')
    for package, version in packages.items():
        entry = records.get('node_modules/' + package)
        if not isinstance(entry, dict) or entry.get('version') != version or 'name' in entry:
            raise ValueError('it does not record ' + package + ' at ' + version)
    return lock


def _bundle_owner(records, path):
    """The record whose checked tarball carries a bundled record: its nearest enclosing package that is not
    itself bundled, or None for a top-level or orphaned record (nothing would carry it)."""
    while '/node_modules/' in path:
        path = path.rsplit('/node_modules/', 1)[0]
        parent = records.get(path)
        if not isinstance(parent, dict):
            return None
        if parent.get('inBundle') is not True:
            return path
    return None


def _checked_record(records, path, entry, what) -> str:
    """The package name of one lock record that checks, or ValueError naming `what` and the record: a package
    path, an exact name and version, no link, and its registry tarball with a sha512 integrity (a bundled
    record is covered by the tarball of the package that carries it)."""
    where = str(path)[:120]
    if not isinstance(path, str) or not LOCK_PATH.fullmatch(path) or not isinstance(entry, dict):
        raise ValueError(what + ' is refused: ' + where + ' is not a package record.')
    name = entry.get('name', path.rsplit('node_modules/', 1)[1])
    version = entry.get('version')
    if not (isinstance(name, str) and NPM_PACKAGE.fullmatch(name)) or not (isinstance(version, str) and LOCK_VERSION.fullmatch(version)):
        raise ValueError(what + ' is refused: ' + where + ' has no exact name and version.')
    if 'link' in entry:
        raise ValueError(what + ' is refused: ' + where + ' is a link.')
    if entry.get('inBundle') is True and 'resolved' not in entry and 'integrity' not in entry:
        if _bundle_owner(records, path) is None:     # the owner itself is checked as a record here
            raise ValueError(what + ' is refused: ' + where + ' is marked bundled, but no checked package '
                             'tarball encloses it.')
    elif entry.get('resolved') != NPM_REGISTRY + name + '/-/' + name.split('/')[-1] + '-' + version + '.tgz':
        raise ValueError(what + ' is refused: ' + where + ' comes from ' + str(entry.get('resolved'))[:80]
                         + ', not its registry tarball.')
    elif not (isinstance(entry.get('integrity'), str) and SRI.fullmatch(entry['integrity'])):
        raise ValueError(what + ' is refused: ' + where + ' has no sha512 integrity.')
    return name


def checked_npm_lock(text, packages) -> dict:
    """The npm lock a maintenance run hands to the owner's npm, accepted only when every record checks: a v3
    lock for exactly these top-level versions; each record at a package path, an exact version, its tarball
    on the public registry by exact name and version, and a sha512 integrity (a bundled record is covered by
    its parent's tarball); no links, local files or git sources; and install scripts only from the packages
    the reviewed policy allows (NPM_ALLOWED_SCRIPTS), or from an optional record for another operating system
    that is never installed here."""
    try:
        lock = _lock_top(text, packages)
    except ValueError as error:
        raise ValueError('The npm lock is refused: ' + str(error) + '.') from None
    for path, entry in lock['packages'].items():
        if path == '':
            continue
        name = _checked_record(lock['packages'], path, entry, 'The npm lock')
        where = str(path)[:120]
        if entry.get('hasInstallScript') and name not in NPM_ALLOWED_SCRIPTS and not (
                entry.get('optional') is True and isinstance(entry.get('os'), list) and entry['os']
                and all(isinstance(o, str) and o != 'linux' and not o.startswith('!') for o in entry['os'])):
            raise ValueError('The npm lock is refused: ' + where + ' carries an install script the reviewed policy '
                             'does not allow.')
    return lock


def _npm_bins(tree, packages) -> dict:
    links = {}
    for package in packages:
        meta = json.loads((tree / 'node_modules' / package / 'package.json').read_text())
        bins = meta.get('bin') or {}
        if isinstance(bins, str):
            bins = {package.split('/')[-1]: bins}
        for name, rel in bins.items():
            if not re.fullmatch(r'[A-Za-z0-9._-]+', name):
                raise ValueError('Unsafe npm bin name ' + repr(name) + ' in ' + package)
            links[name] = tree / 'node_modules' / package / rel
    return links


def _link(link: pathlib.Path, target: pathlib.Path):
    tmp = link.with_name('.' + link.name + '.om-new')
    tmp.unlink(missing_ok=True)
    os.symlink(os.path.relpath(target, link.parent), tmp)
    os.lchown(tmp, *uidgid())
    os.replace(tmp, link)


def install_npm_locked(manifest, lock) -> pathlib.Path:
    """Install the npm tools exactly as the lock says, beside the previous set, then switch the
    launchers to it. The same lock twice installs nothing; the previous set stays for rollback."""
    import shutil
    packages = json.loads(manifest)['dependencies']
    if json.loads(manifest).get('allowScripts') != {name: True for name in NPM_ALLOWED_SCRIPTS}:
        raise ValueError('the npm tool manifest does not carry the reviewed install-script policy; nothing was installed.')
    ident = hashlib.sha256((manifest + lock).encode()).hexdigest()[:16]
    tree = NPM_TREES / ident
    _owned_dir(NPM_TREES)
    if not (tree / '.ce-complete').is_file():
        stage = NPM_TREES / ('.stage-' + ident)
        shutil.rmtree(stage, ignore_errors=True)
        shutil.rmtree(tree, ignore_errors=True)
        _owned_dir(stage)
        for name, text in (('package.json', manifest), ('package-lock.json', lock)):
            (stage / name).write_text(text)
            os.chown(stage / name, *uidgid())
        run(as_owner(['/usr/bin/npm', '--prefix', str(stage), 'ci', '--no-audit', '--no-fund', '--loglevel=error',
                      NPM_FETCH_TIMEOUT]), timeout=None)
        for package, version in packages.items():
            got = json.loads((stage / 'node_modules' / package / 'package.json').read_text()).get('version')
            if got != version:
                raise ValueError(package + ' installed ' + str(got) + ', not the locked ' + version + '.')
        (stage / '.ce-complete').write_text(ident + '\n')
        os.chown(stage / '.ce-complete', *uidgid())
        os.rename(stage, tree)
    _owned_dir(NPM_ROOT / 'bin')
    for name, target in _npm_bins(tree, packages).items():
        _link(NPM_ROOT / 'bin' / name, target)
    previous = os.readlink(NPM_TREES / 'current') if (NPM_TREES / 'current').is_symlink() else None
    # Retirement affects only the executable surface; old package sets keep their normal rollback lifecycle.
    (NPM_ROOT / 'bin/copilot').unlink(missing_ok=True)
    _link(NPM_TREES / 'current', tree)
    if os.path.basename(previous or '') == ident:
        return tree  # A replay must not prune the rollback set retained by the original switch.
    keep = {ident, os.path.basename(previous or '')}
    for old in NPM_TREES.iterdir():
        if old.is_dir() and not old.is_symlink() and not old.name.startswith('.') and old.name not in keep:
            shutil.rmtree(old, ignore_errors=True)
    return tree


# ---------- OM Browser's automation engine ----------

#: In the kit: the engine's package.json and package-lock.json (the controller's Node engine).
ENGINE = pathlib.Path('browser/engine')
#: Owner-owned and outside every worker-writable path, like the npm tools: one folder per lock, `current`.
ENGINE_TREES = NPM_ROOT / 'ce-browser-engine'


def browser_engine_inputs(kit) -> tuple | None:
    """(manifest, lock) of the release's browser engine, or None when it ships none."""
    base = pathlib.Path(kit) / ENGINE
    if not (base / 'package-lock.json').is_file():
        return None
    return (base / 'package.json').read_text(), (base / 'package-lock.json').read_text()


def engine_ident(manifest, lock) -> str:
    return hashlib.sha256((manifest + '\0' + lock).encode()).hexdigest()[:16]


def checked_engine_lock(manifest_text, lock_text) -> dict:
    """{package: version} the engine installs, accepted only when the manifest names exact versions and
    the v3 lock records each of them, and every record a production install uses checks
    (_checked_record). Development-only records are left out by --omit=dev and not installed; install
    scripts never run (--ignore-scripts)."""
    what = 'The browser engine lock'
    try:
        manifest, lock = json.loads(manifest_text), json.loads(lock_text)
    except (TypeError, ValueError):
        raise ValueError(what + ' is refused: it or its package.json is not JSON.') from None
    deps = manifest.get('dependencies') if isinstance(manifest, dict) else None
    if not isinstance(deps, dict) or not deps or not all(
            isinstance(k, str) and NPM_PACKAGE.fullmatch(k) and isinstance(v, str) and LOCK_VERSION.fullmatch(v)
            for k, v in deps.items()):
        raise ValueError(what + ' is refused: package.json must name its dependencies at exact versions.')
    records = lock.get('packages') if isinstance(lock, dict) else None
    if not isinstance(lock, dict) or lock.get('lockfileVersion') != 3 or not isinstance(records, dict) \
            or not isinstance(records.get(''), dict) or records[''].get('dependencies') != deps:
        raise ValueError(what + ' is refused: it is not a version 3 lock of exactly the package.json dependencies.')
    for package, version in deps.items():
        entry = records.get('node_modules/' + package)
        if not isinstance(entry, dict) or entry.get('version') != version:
            raise ValueError(what + ' is refused: it does not record ' + package + ' at ' + version + '.')
    for path, entry in records.items():
        if path == '' or (isinstance(entry, dict) and entry.get('dev') is True):
            continue
        _checked_record(records, path, entry, what)
    return deps


def browser_engine_state(kit) -> dict:
    """{'state': 'absent' | 'current' | 'install', 'ident': ...} without changing anything."""
    inputs = browser_engine_inputs(kit)
    if inputs is None:
        return {'state': 'absent', 'detail': 'this release ships no browser engine'}
    ident = engine_ident(*inputs)
    current = ENGINE_TREES / 'current'
    if (ENGINE_TREES / ident / '.ce-complete').is_file() and current.is_symlink() and os.readlink(current) == ident:
        return {'state': 'current', 'ident': ident}
    return {'state': 'install', 'ident': ident}


def install_browser_engine(kit) -> dict:
    """The engine's npm dependencies, installed as the owner from the release's reviewed lock into
    ENGINE_TREES/<ident>, then `current` pointed at it; the previous tree stays for rollback. Runs only
    when the lock changed (the same lock twice installs nothing), and a release without a lock has
    nothing to do. Verified like the npm tools: the lock checks before npm sees it, and every top-level
    package installed is the locked version."""
    import shutil
    state = browser_engine_state(kit)
    if state['state'] != 'install':
        return state
    with update_progress('browser-engine'):
        manifest, lock = browser_engine_inputs(kit)
        ident = state['ident']
        deps = checked_engine_lock(manifest, lock)
        tree = ENGINE_TREES / ident
        _owned_dir(ENGINE_TREES)
        if not (tree / '.ce-complete').is_file():
            stage = ENGINE_TREES / ('.stage-' + ident)
            shutil.rmtree(stage, ignore_errors=True)
            shutil.rmtree(tree, ignore_errors=True)
            _owned_dir(stage)
            for name, text in (('package.json', manifest), ('package-lock.json', lock)):
                (stage / name).write_text(text)
                os.chown(stage / name, *uidgid())
            run(as_owner(['/usr/bin/npm', '--prefix', str(stage), 'ci', '--ignore-scripts', '--omit=dev', '--no-audit',
                          '--no-fund', '--loglevel=error', NPM_FETCH_TIMEOUT]), timeout=None)
            for package, version in deps.items():
                try:
                    got = json.loads((stage / 'node_modules' / package / 'package.json').read_text()).get('version')
                except (OSError, ValueError):
                    got = None
                if got != version:
                    raise ValueError('The browser engine installed ' + package + ' ' + str(got) + ', not the locked '
                                     + version + '; its previous dependencies stay current.')
            (stage / '.ce-complete').write_text(ident + '\n')
            os.chown(stage / '.ce-complete', *uidgid())
            os.rename(stage, tree)
        current = ENGINE_TREES / 'current'
        previous = os.readlink(current) if current.is_symlink() else None
        _link(current, tree)
        keep = {ident, os.path.basename(previous or '')}
        for old in ENGINE_TREES.iterdir():
            if old.is_dir() and not old.is_symlink() and not old.name.startswith('.') and old.name not in keep:
                shutil.rmtree(old, ignore_errors=True)
        return {'state': 'installed', 'ident': ident, 'previous': previous}


def _run_claude_installer(argv, guard):
    """Show installer progress as it happens and retain only a redacted diagnostic tail."""
    from collections import deque
    from threading import Thread
    from om_redact import ANSI, sanitize

    lines = deque(maxlen=8)
    read_fd, write_fd = os.pipe()

    def relay():
        private_key = False
        with os.fdopen(read_fd, 'rb') as source:
            while raw := source.readline(4097):
                if len(raw) > 4096:
                    # A discarded portion could contain a key header. Resume at a complete footer.
                    private_key = True
                    while raw and not raw.endswith(b'\n'):
                        raw = source.readline(4097)
                    continue
                for line in ANSI.sub('', raw.decode(errors='replace')).splitlines():
                    if '-----BEGIN ' in line and 'PRIVATE KEY' in line:
                        private_key = True
                    if private_key:
                        if '-----END ' in line and 'PRIVATE KEY' in line:
                            private_key = False
                        continue
                    clean = sanitize(line)[0].strip()
                    if clean:
                        print(clean, flush=True)
                        lines.append(clean)

    reader = Thread(target=relay)
    reader.start()
    failure = None
    try:
        run(as_owner(argv), timeout=None, stdout=write_fd, stderr=subprocess.STDOUT, pass_fds=(guard,))
    except subprocess.CalledProcessError as error:
        failure = error
    finally:
        os.close(write_fd)
        reader.join()
    diagnostic = '\nClaude installer output follows.\n' + '\n'.join(lines)[-1200:] if lines else ''
    return failure, diagnostic


def _download_claude(version, binary, guard):
    url = f"{CLAUDE_RELEASES}/{version}/{PLATFORMS['claude']}/claude"
    stall = str(DOWNLOAD_STALL_SECONDS)
    with binary.open('xb') as out:
        # Both output streams are redirected so as_owner keeps the binary data and diagnostics separate.
        try:
            run(as_owner(['/usr/bin/curl', '--disable', '--fail', '--silent', '--show-error', '--location',
                          '--proto', '=https', '--proto-redir', '=https', '--connect-timeout', stall,
                          '--speed-limit', '1', '--speed-time', stall, '--output', '-', url]),
                timeout=None, stdout=out, stderr=subprocess.PIPE, pass_fds=(guard,))
        except subprocess.CalledProcessError as error:
            from om_redact import sanitize
            detail = sanitize(error.stderr or '')[0].strip()[-300:]
            raise ValueError(f'Claude download failed (curl exit {error.returncode}). {detail}'.rstrip()) from error
        finally:
            update_bytes(os.fstat(out.fileno()).st_size)


def install_claude(kit, pin, version, sha256):
    """Use the selected binary itself to run Claude's native installer."""
    if not EXACT.fullmatch(str(version)) or claude_digest(version) != sha256:
        raise ValueError('Anthropic no longer publishes Claude ' + version + ' with the pinned sha256; nothing '
                         'was installed. A changed artifact is reviewed, never re-pinned to fit.')
    import shutil
    with _claude_scratch() as (folder, guard):
        os.mkdir(folder.name, mode=0o700, dir_fd=guard)
        try:
            binary, cache = folder / 'claude', folder / 'cache'
            _download_claude(version, binary, guard)
            if file_sha256(binary) != sha256:
                raise ValueError('The downloaded Claude binary does not match the pinned sha256; nothing was installed.')
            # The owner may execute the verified file and write the native installer's private cache.
            # The staging directory and binary remain protected through execution.
            uid, gid = uidgid()
            cache.mkdir(mode=0o700)
            os.chown(cache, uid, gid)
            os.chown(binary, -1, gid)
            binary.chmod(0o550)
            os.chown(folder, -1, gid)
            folder.chmod(0o710)
            link = HOME / '.local/bin/claude'
            before = os.readlink(link) if link.is_symlink() else None
            failure, diagnostic = _run_claude_installer(
                ['/usr/bin/env', 'XDG_CACHE_HOME=' + str(cache), str(binary), 'install', version], guard)
        finally:
            shutil.rmtree(folder.name, ignore_errors=True, dir_fd=guard)
    installed = HOME / '.local/share/claude/versions' / version
    if _owner_file_sha256(installed) == sha256:
        if failure is not None:
            raise ValueError('The Claude installer exited ' + str(failure.returncode) + ' after installing the '
                             'pinned binary, which was verified and kept.' + diagnostic) from failure
        return
    # Never leave the owner's launcher on a binary the pin rejects: remove the rejected file (a
    # planted link is removed, never followed), and move the launcher only if it points there,
    # back to where it was before the run, or away, so Claude reads missing.
    if os.path.lexists(installed):
        installed.unlink()
    now = os.readlink(link) if link.is_symlink() else None
    restored = False
    if now is not None and os.path.normpath(link.parent / now) == str(installed):
        previous = os.path.normpath(link.parent / before) if before is not None else None
        if previous is not None and previous != str(installed) and os.path.exists(previous):
            _link(link, pathlib.Path(previous))
            restored = True
        else:
            link.unlink()
    if failure is not None:
        raise ValueError('The Claude installer exited ' + str(failure.returncode) + ' and left no pinned binary; '
                         'what it left was removed' + (' and the previous launcher restored.' if restored else '.')
                         + diagnostic) from failure
    raise ValueError(str(installed) + ' is not the pinned Claude binary; it was removed'
                     + (' and the previous launcher restored.' if restored else '.') + diagnostic)


def _owner_file_sha256(path) -> str | None:
    """The digest of a regular file the owner owns, read without following a link; None otherwise."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)    # a FIFO never blocks the check
    except OSError:
        return None
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_uid != uidgid()[0]:
        os.close(fd)
        return None
    try:
        with os.fdopen(fd, 'rb') as f:
            return hashlib.file_digest(f, 'sha256').hexdigest()
    except OSError:
        return None


JUNIE_SKIP = 'the checked installer for Junie comes later'


def skip_junie(as_json=False):
    if as_json:
        print(json.dumps({'skipped': {'junie': JUNIE_SKIP}}))
    else:
        echo('Junie skipped: ' + JUNIE_SKIP + '.')
    return 0


def pinned_agy_problem(pin) -> str | None:
    """Check the active reviewed agy installation without running it."""
    from om_toolchain import observe
    version, digest = pin.get('agy'), pin.get('agy_sha256')
    if not version or not digest or observe('agy')['value'] != version:
        return None
    binary = HOME / '.local/share/agy/versions' / version / 'agy'
    if _owner_file_sha256(binary) != digest:
        return f'agy {version} binary does not match its reviewed SHA-256'
    return None


def legacy_agy_version() -> str | None:
    from om_toolchain import agy_version_path
    try:
        target = (HOME / '.local/bin/agy').resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    return agy_version_path(target) if target.name == 'agy' else None


def install_agy(version, url, sha512, sha256=None) -> dict:
    """Install Antigravity CLI (agy) natively from its official release tarball with sha512 and optional sha256 verification."""
    import io
    import tarfile
    from om_toolchain import AGY_NO_UPDATE
    if not isinstance(version, str) or not EXACT.fullmatch(version):
        raise ValueError('Antigravity CLI version must be exact: ' + repr(version))
    if not isinstance(url, str) or not AGY_URL_RE.fullmatch(url):
        raise ValueError('Antigravity CLI url is not an official linux-x64 tarball: ' + repr(url))
    if not isinstance(sha512, str) or not re.fullmatch(r'[0-9a-f]{128}', sha512):
        raise ValueError('Antigravity CLI sha512 is malformed.')
    if sha256 is not None and (not isinstance(sha256, str) or not re.fullmatch(r'[0-9a-f]{64}', sha256)):
        raise ValueError('Antigravity CLI sha256 is malformed.')
    raw = fetch(url, limit=AGY_TARBALL_LIMIT)
    update_bytes(len(raw))
    if hashlib.sha512(raw).hexdigest() != sha512:
        raise ValueError('Antigravity CLI tarball sha512 does not match; nothing was installed.')
    version_dir = HOME / '.local/share/agy/versions' / version
    dest = version_dir / 'agy'
    _owned_dir(version_dir, 0o755)
    _owned_dir(HOME / '.local/bin')
    owner = uidgid()
    dir_fd = os.open(version_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    tmp_name = '.agy.om-new'
    staged = False
    actual_sha256 = None
    try:
        try:
            with tarfile.open(fileobj=io.BytesIO(raw), mode='r|gz') as archive:
                for member in archive:
                    raw_name = member.name
                    if raw_name.startswith('/') or '..' in pathlib.PurePosixPath(raw_name).parts:
                        raise ValueError('Antigravity CLI tarball contains unsafe path: ' + repr(raw_name))
                    norm = raw_name[2:] if raw_name.startswith('./') else raw_name
                    if member.isdir() and norm in ('.', './', ''):
                        continue
                    if not member.isfile() or norm not in ('agy', 'antigravity'):
                        raise ValueError('Antigravity CLI tarball contains unexpected member: ' + repr(raw_name))
                    if staged:
                        raise ValueError('Antigravity CLI tarball contains duplicate agy binary.')
                    if not 0 < member.size <= AGY_BINARY_LIMIT:
                        raise ValueError('Antigravity CLI binary size is out of bounds.')
                    stream = archive.extractfile(member)
                    if stream is None:
                        raise ValueError('Antigravity CLI binary could not be extracted.')
                    try:
                        os.unlink(tmp_name, dir_fd=dir_fd)
                    except FileNotFoundError:
                        pass
                    fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                                 0o755, dir_fd=dir_fd)
                    staged = True
                    digest = hashlib.sha256()
                    total = 0
                    with os.fdopen(fd, 'wb') as out:
                        while chunk := stream.read(65536):
                            total += len(chunk)
                            if total > member.size or total > AGY_BINARY_LIMIT:
                                raise ValueError('Antigravity CLI binary length exceeds declared or allowed limit.')
                            digest.update(chunk)
                            out.write(chunk)
                        if total != member.size:
                            raise ValueError('Antigravity CLI binary length mismatch.')
                        out.flush()
                        os.fsync(out.fileno())
                        os.fchown(out.fileno(), *owner)
                        os.fchmod(out.fileno(), 0o755)
                    actual_sha256 = digest.hexdigest()
        except (tarfile.TarError, EOFError, OSError) as error:
            raise ValueError('Antigravity CLI tarball is malformed: ' + str(error)) from error
        if not staged or actual_sha256 is None:
            raise ValueError('Antigravity CLI tarball does not contain the agy binary.')
        if sha256 is not None and actual_sha256 != sha256:
            raise ValueError('Antigravity CLI binary sha256 does not match the pin; nothing was installed.')
        launcher_stage = '.launch-agy.om-new'
        try:
            try:
                os.unlink(launcher_stage, dir_fd=dir_fd)
            except FileNotFoundError:
                pass
            fd = os.open(launcher_stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC,
                         0o755, dir_fd=dir_fd)
            with os.fdopen(fd, 'w') as launcher:
                launcher.write(f'#!/bin/sh\nexport {AGY_NO_UPDATE}\nexec {shlex.quote(str(dest))} "$@"\n')
                launcher.flush()
                os.fchown(launcher.fileno(), *owner)
                os.fchmod(launcher.fileno(), 0o755)
                os.fsync(launcher.fileno())
            os.replace(launcher_stage, 'launch-agy', src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        finally:
            try:
                os.unlink(launcher_stage, dir_fd=dir_fd)
            except FileNotFoundError:
                pass
        os.replace(tmp_name, 'agy', src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        staged = False
    except BaseException:
        if staged:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass
        raise
    finally:
        os.close(dir_fd)
    if _owner_file_sha256(dest) != actual_sha256:
        raise ValueError('Installed Antigravity CLI binary could not be verified.')
    _link(HOME / '.local/bin/agy', version_dir / 'launch-agy')
    return {'version': version, 'sha256': actual_sha256}


def governed_boundary():
    """A governed update may finish its current transaction, but admit no next one
    after cancellation or changed approval inputs. Owner-terminal updates have no op id."""
    import om_hold
    om_hold.assert_no_hold('machine.update.boundary')
    op_id = os.environ.get('OM_ADMIN_OPERATION')
    if not op_id:
        return
    import om_admin as adm
    import om_admin_capabilities as caps
    from om_admin_families import PlanError
    admin = adm.Admin()
    op = admin.store.read(op_id)
    if op['state'] not in ('starting', 'running'):
        raise ValueError('Governed maintenance stopped at a safe boundary: ' + op['state'])
    try:
        admin.effect_binding(op, caps.get(op['capability']))
        admin.store.update(op_id, lambda o: admin.effect_binding(o, caps.get(o['capability']), locked=True))
    except (adm.Refusal, PlanError, ValueError) as e:
        raise ValueError('Governed maintenance stopped at a safe boundary: ' + str(e)) from None


def _install_user_tools(resolved, kit, pinned=False):
    """Claude, agy, the npm tools and Oh My Zsh at the resolved identities.

    `pinned` is the bootstrap: everything comes from the reviewed pins, including the npm lock.
    Otherwise the versions were resolved by `plan`; the npm lock is resolved here, recorded in the
    installed tree, and `update pins` publishes that exact lock."""
    pin = json.loads((kit / 'templates/toolchain.json').read_text())
    tools = resolved['tools']
    only = set(resolved.get('only') or ()) if not pinned else set()
    want = lambda name: not only or name in only          # noqa: E731
    if only == {'junie'}:
        skip_junie()
        return
    if _command(['/usr/bin/npm', '--version']).split('.')[0] != '12':
        raise ValueError('npm major changed after Arch upgrade; review its install-script policy (allowScripts) before installing user tools.')
    for d in (HOME / '.local/share/pnpm/bin', HOME / '.cache/pnpm/store'):
        _owned_dir(d)
    if want('claude'):
        governed_boundary()
        with update_progress('claude'):
            install_claude(kit, pin, tools['claude'], tools['claude_sha256'])
    if want('junie'):
        skip_junie()
    if want('agy'):
        governed_boundary()
        with update_progress('agy'):
            installed_agy = install_agy(tools['agy'], tools['agy_url'], tools['agy_sha512'], tools.get('agy_sha256'))
            tools['agy_sha256'] = installed_agy['sha256']
    if not only or only & set(NPM_NAMES):
        with update_progress('npm tools'):
            _install_npm_tools(resolved, kit, tools, pinned)
    if want('oh-my-zsh'):
        governed_boundary()
        with update_progress('oh-my-zsh'):
            install_omz(pin['oh_my_zsh']['repo'], tools['oh_my_zsh'])


def _install_npm_tools(resolved, kit, tools, pinned):
    if not pinned and resolved.get('npm_locked'):
        manifest, lock = resolved['npm_locked']['manifest'], resolved['npm_locked']['lock']
    elif pinned:
        manifest, lock = reviewed_npm(kit)
    else:
        try:
            manifest, lock = resolve_npm_lock(tools['npm'], base_npm_lock(resolved))
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            # Resolving the lock is version discovery: it failed before anything was installed.
            raise DiscoveryError('npm lock resolution failed: ' + str(error)[:200]) from None
    if json.loads(manifest)['dependencies'] != tools['npm']:
        raise ValueError('The npm lock does not describe the selected npm tool versions.')
    # Checked where it is consumed, whoever resolved it: a lock that fails is never handed to npm.
    try:
        checked_npm_lock(lock, tools['npm'])
    except ValueError as error:
        if pinned or resolved.get('npm_locked'):
            raise
        raise DiscoveryError(str(error)) from None
    governed_boundary()
    install_npm_locked(manifest, lock)
    pnpm = str(NPM_ROOT / 'bin/pnpm')
    run(as_owner([pnpm, 'config', 'set', 'global-bin-dir', str(HOME / '.local/share/pnpm/bin'), '--global']))
    run(as_owner([pnpm, 'config', 'set', 'store-dir', str(HOME / '.cache/pnpm/store'), '--global']))


def install_omz(repo, commit):
    omz = HOME / '.oh-my-zsh'
    if omz.exists() and not (omz / '.git').is_dir():
        raise ValueError('Oh My Zsh path is not a Git checkout; preserving it.')
    if omz.exists():
        if _command(['/usr/bin/git', '-C', str(omz), 'status', '--porcelain']):
            raise ValueError('Oh My Zsh checkout is dirty; preserving it.')
        run(as_owner(['/usr/bin/git', '-C', str(omz), 'fetch', '--quiet', repo, commit]), timeout=120)
        run(as_owner(['/usr/bin/git', '-C', str(omz), 'checkout', '--quiet', '--detach', commit]), timeout=60)
    else:
        run(as_owner(['/usr/bin/git', 'clone', '--quiet', '--depth', '1', '--revision=' + commit, repo, str(omz)]), timeout=120)
    if _command(['/usr/bin/git', '-C', str(omz), 'rev-parse', 'HEAD']) != commit:
        raise ValueError('Oh My Zsh did not reach selected commit.')


# ---------- --missing: install what is declared and absent, at the reviewed pins ----------

MISSING_COMMAND = 'sudo omctl host update apply --missing'
NPM_TOOLS_ = ('pnpm', 'codex', 'vercel', 'neonctl')


def missing_components(kit, role) -> dict:
    """What `--missing` would install and what it leaves alone, and why. Nothing upstream is
    asked: packages come from the current sync database, tools from the reviewed pins.

    A declared package is installed only when nothing already installed would change with it;
    a tool only when it is proven absent. A tool present at another version is a conflict to
    reconcile deliberately, never a downgrade."""
    import om_install, om_toolchain
    out = {'packages': [], 'targets': [], 'package_blocked': None, 'tools': [], 'conflicts': [],
           'not_inspectable': []}
    missing = om_install.missing_packages(role)
    if missing:
        import subprocess
        quiet = subprocess.DEVNULL        # a provider or conflict question must not wait for an answer
        rc, text = capture(['pacman', '-S', '--needed', '--print', '--print-format', '%n %v', *missing], timeout=120,
                           stdin=quiet)
        targets = [line.split() for line in text.splitlines() if len(line.split()) == 2 and not line.startswith(('error', 'warning'))]
        qrc, ahead = capture(['pacman', '-Qu'], timeout=120, stdin=quiet)
        if 'error:' in ahead:
            qrc = 127
        # IgnorePkg entries stay behind on purpose; --system would not move them either.
        ahead = [line for line in ahead.splitlines() if '->' in line and not line.rstrip().endswith('[ignored]')]
        if rc or 'error:' in text:
            out['package_blocked'] = ('the sync database cannot provide them (' + (text.splitlines() or [''])[0][:160]
                                      + '); refresh it with the full upgrade: sudo omctl host update apply --system')
        elif qrc not in (0, 1) or ahead:
            # Built against the newer database, a new package could need libraries this system lacks.
            out['package_blocked'] = (('the sync database is newer than the installed system (' + str(len(ahead))
                                       + ' upgradable, such as ' + ahead[0][:80] + ')' if ahead else
                                       'pacman -Qu could not say whether the sync database is newer than the system')
                                      + '; installing from it would be a partial upgrade; use sudo omctl host update apply --system')
        else:
            hrc, have = capture(['pacman', '-Q', *[n for n, _ in targets]], timeout=120, stdin=quiet)
            installed = dict(line.split(None, 1) for line in have.splitlines()
                             if len(line.split(None, 1)) == 2 and not line.startswith('error'))
            upgrades = [n + ' ' + installed[n] + ' -> ' + v for n, v in targets if n in installed]
            if hrc not in (0, 1):       # 1 is "some are not installed", which is the point
                out['package_blocked'] = ('pacman -Q could not say which of them are installed; nothing is installed '
                                          'without that; use sudo omctl host update apply --system')
            elif upgrades:
                out['package_blocked'] = ('installing them would also upgrade ' + ', '.join(upgrades[:5]) + ': that is a '
                                          'partial upgrade; use sudo omctl host update apply --system')
            out['targets'] = [n + ' ' + v for n, v in targets]
        out['packages'] = missing
    if role != 'dev':
        return out
    pin = json.loads((kit / 'templates/toolchain.json').read_text())
    observed = om_toolchain.observations()
    import om_inventory
    # The tools CE installs at their pins, from the one inventory.
    wanted = {tool: om_inventory.pin_value(pin, path) for tool, path in om_inventory.pinned_tools().items()}
    for tool, version in wanted.items():
        o = observed.get(tool, {'state': 'unknown', 'reason': 'not observed'})
        if o['state'] == 'missing':
            out['tools'].append(tool)
        elif o['state'] == 'unknown':
            out['not_inspectable'].append(tool + ': ' + o['reason'][:120])
    npm_missing = [t for t in out['tools'] if t in NPM_TOOLS_]
    if npm_missing:
        # The reviewed lock installs the whole npm set; a member at another version would move.
        moved = [t + ' ' + str(observed[t]['value']) + ' (pin ' + wanted[t] + ')' for t in NPM_TOOLS_
                 if observed[t]['state'] == 'present' and observed[t]['value'] != wanted[t]]
        moved += [t + ' (its version could not be read)' for t in NPM_TOOLS_ if observed[t]['state'] == 'unknown']
        if moved:
            out['tools'] = [t for t in out['tools'] if t not in NPM_TOOLS_]
            out['conflicts'].append('npm tools ' + ', '.join(npm_missing) + ' are missing, but the reviewed lock would '
                                    'also change ' + ', '.join(moved) + '; reconcile with --system or update pins first')
    return out


def apply_missing(kit, role) -> int:
    """Install the declared components that are absent now, after the release: the plan's list is
    only what was shown. Whatever can be done is done; anything blocked is reported with its resume
    command, and the run then exits 1."""
    if role == 'dev':
        import om_hold
        om_hold.assert_no_hold('machine.update.missing')
        skip_junie()
    import subprocess
    import om_install
    try:
        found = missing_components(kit, role)
    except (OSError, ValueError) as error:
        echo('✕ Not installed: nothing; the declared components could not be inspected (' + str(error)[:200] + ').')
        echo('Resume with ' + MISSING_COMMAND + ' once the reason above is resolved.')
        return 1
    blocked = list(found['conflicts']) + ['not inspectable: ' + x for x in found['not_inspectable']]
    done, packages = [], []
    from om_network import query
    if (found['packages'] and not found['package_blocked']) or found['tools']:
        if not query()['healthy']:
            raise ValueError('DNS preflight failed; nothing was installed.')
    if found['packages'] and found['package_blocked']:
        blocked.append('packages ' + ' '.join(found['packages']) + ': ' + found['package_blocked'])
    elif found['packages']:
        if role == 'dev':
            import om_hold
            om_hold.assert_no_hold('machine.update.missing')
        confirm('Install the missing declared packages ' + ' '.join(found['packages']) + ' from the current sync '
                'database (' + ', '.join(found['targets']) + '). Nothing already installed changes.', 'PACKAGES')
        if role == 'dev':
            import om_hold
            om_hold.assert_no_hold('machine.update.missing')
        try:
            from om_manage import pacman_answers
            with update_progress('pacman (missing)'):
                run(['pacman', '-S', '--needed', *pacman_answers(), *found['packages']], timeout=None)
                still = om_install.missing_packages(role)
                if still:
                    raise ValueError('pacman finished but ' + ' '.join(still) + ' is still missing')
            done.append('packages ' + ' '.join(found['packages']))
            packages = [target.split()[0] for target in found['targets']]
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            blocked.append('packages ' + ' '.join(found['packages']) + ': ' + str(error)[:200])
    tools = []
    if role == 'dev' and found['tools']:
        pin = json.loads((kit / 'templates/toolchain.json').read_text())
        import om_orca_update, om_toolchain
        npm_tried = False
        for tool in found['tools']:
            import om_hold
            om_hold.assert_no_hold('machine.update.missing')
            if tool in NPM_TOOLS_:
                if npm_tried:
                    continue            # one locked set: installed or refused once for all its members
                npm_tried = True
            try:
                # Orca reports its own transaction, also used by the standalone updater.
                progress = (contextlib.nullcontext() if tool == 'orca'
                            else update_progress('npm tools' if tool in NPM_TOOLS_ else 'Pod' if tool == 'pod' else tool))
                with progress:
                    if tool == 'claude':
                        install_claude(kit, pin, pin['claude'], pin['claude_sha256'])
                    elif tool == 'agy':
                        install_agy(pin['agy'], pin['agy_url'], pin['agy_sha512'], pin['agy_sha256'])
                    elif tool in NPM_TOOLS_:
                        manifest, lock = reviewed_npm(kit)
                        if json.loads(manifest)['dependencies'] != pin['npm_packages']:
                            raise ValueError('The npm lock does not describe the reviewed npm tool versions.')
                        checked_npm_lock(lock, pin['npm_packages'])
                        install_npm_locked(manifest, lock)
                    elif tool == 'oh-my-zsh':
                        install_omz(pin['oh_my_zsh']['repo'], pin['oh_my_zsh']['commit'])
                    elif tool == 'pod':
                        install_pod(pin)
                    elif tool == 'orca':
                        with om_orca_update.management():
                            om_orca_update.install_pinned_release(pin['orca'], pin['orca_sha256'], pin['orca_size'])
            except (OSError, ValueError, subprocess.CalledProcessError) as error:
                blocked.append(('npm tools' if tool in NPM_TOOLS_ else tool) + ': ' + str(error)[:200])
        for tool in found['tools']:
            if any(b.startswith(tool + ':') or (tool in NPM_TOOLS_ and b.startswith('npm tools:')) for b in blocked):
                continue
            o = om_toolchain.observe(tool, execute=True)
            if o['state'] != 'present':
                blocked.append(tool + ': installed but not verified (' + o['reason'][:120] + ')')
            else:
                tools.append(tool)
        if tools:
            done.append(', '.join(tools))
    try:
        _note_installed(tools, packages)
    except OSError as error:
        blocked.append('the machine lock was not updated (' + str(error)[:160] + '); update status may report '
                       'what was installed as drift')
    for line in done:
        echo('✓ Installed ' + line + ' at the reviewed pins.')
    for line in blocked:
        echo('✕ Not installed: ' + line)
    if not done and not blocked:
        echo('Nothing declared is missing.')
    if blocked:
        echo('Resume with ' + MISSING_COMMAND + ' once the reasons above are resolved; what was installed stays.')
    return 1 if blocked else 0


def _note_installed(tools, packages=()):
    """Record what --missing installed in the machine lock, without touching any other entry: the
    tools' versions and, where the lock records Arch packages, the packages it added."""
    import om_toolchain
    if not tools and not packages:
        return
    try:
        data = json.loads(LOCK.read_text()) if LOCK.is_file() else None
    except (OSError, ValueError):
        return
    if not isinstance(data, dict) or not isinstance(data.get('versions'), dict):
        return
    for tool in tools:
        value = om_toolchain.observe(tool)['value']
        if value is not None:
            data['versions'][tool] = value
    # Only into a recorded list: an empty one means the lock compares no packages at all, and one
    # entry would make every other installed package read as drift.
    if packages and isinstance(data.get('arch_packages'), dict) and data['arch_packages']:
        try:
            installed = package_versions()
        except ValueError:
            installed = {}              # unread: those packages show as drift, never as recorded
        for name in packages:
            if installed.get(name) is not None:
                data['arch_packages'][name] = installed[name]
    atomic(LOCK, json.dumps(data, indent=2) + '\n', 0o644)


POD_RECORD = HOME / '.local/share/pod/install.json'


def pod_installed() -> dict | None:
    """What Pod's installer or OS placement recorded: its version and bundle digest, or None."""
    try:
        import om_pod_install
        data = om_pod_install.read_receipt(POD_RECORD)
        return data.get('target') if data and data.get('status') == 'installed' else None
    except (OSError, ValueError, AttributeError):
        return None


def install_pod(pin):
    """Pod at the pinned commit: a local archive of that commit, installed by that commit's own
    installer, and accepted only when the actual authored bytes match the pinned bundle."""
    import om_pod_install, shutil, tempfile
    if om_pod_install.is_os_managed(HOME, env={}):
        raise ValueError('Pod is managed by OS; repair or update it via OS: ' + om_pod_install.OS_REPAIR)
    p = pin['pod']
    stage = pathlib.Path(tempfile.mkdtemp(prefix='om-pod-'))
    try:
        os.chown(stage, *uidgid())
        repo = stage / 'repo'
        git = ['/usr/bin/git', '-C', str(repo)]
        run(as_owner(['/usr/bin/git', 'init', '--quiet', str(repo)]), timeout=60)
        run(as_owner([*git, 'fetch', '--quiet', '--depth', '1', p['repo'], p['commit']]), timeout=300)
        if _command([*git, 'rev-parse', 'FETCH_HEAD^{commit}']) != p['commit']:
            raise ValueError('Pod ' + p['commit'][:12] + ' could not be fetched exactly.')
        run(as_owner([*git, 'archive', '--format=tar.gz', '--prefix=pod/', '-o', str(stage / 'pod.tar.gz'), p['commit']]),
            timeout=120)
        update_bytes((stage / 'pod.tar.gz').stat().st_size)
        import subprocess
        script = run(as_owner([*git, 'show', p['commit'] + ':install.sh']), timeout=60, stdout=subprocess.PIPE)
        (stage / 'install.sh').write_text(script.stdout)
        os.chown(stage / 'install.sh', *uidgid())
        # The owner's CE environment, as in their shell: Pod links itself into CLAUDE_CONFIG_DIR and
        # CODEX_HOME, and refuses their fallback ~/.claude, which CE makes a link to the former.
        owner_env = [k + '=' + v for k, v in env_values().items()]
        run(as_owner(['/usr/bin/env', *owner_env, 'POD_INSTALL_SOURCE=file://' + str(stage / 'pod.tar.gz'),
                      '/usr/bin/sh', str(stage / 'install.sh')]), timeout=None)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    from om_toolchain import verify_pod_pin
    verify_pod_pin(p)


def pinned(kit):
    """A resolved-shaped plan built from the reviewed pins, never from upstream."""
    import om_install
    pin = json.loads((kit / 'templates/toolchain.json').read_text())
    return {'role': 'dev', 'arch_transaction': None, 'packages': om_install.DEV_PACKAGES,
            'tools': {'npm': dict(pin['npm_packages']), 'oh_my_zsh': pin['oh_my_zsh']['commit'],
                      'orca': pin['orca'], 'orca_sha256': pin['orca_sha256'], 'orca_size': pin['orca_size'],
                      'claude': pin['claude'], 'claude_sha256': pin['claude_sha256'],
                      'agy': pin['agy'], 'agy_url': pin['agy_url'],
                      'agy_sha512': pin['agy_sha512'], 'agy_sha256': pin['agy_sha256']}}


def install_pinned(kit):
    """Fresh-machine bootstrap of the developer tools and the first Orca release.

    Installs the pinned developer tools during fresh-machine foundation. Pins are the authority; nothing
    asks upstream what is newest, and nothing here runs a package transaction.
    Refused while Orca is running: provider binaries must not change under a live
    service. Writes the machine
    lock; leaves no candidate pin, because the pins were the input."""
    import om_hold
    om_hold.assert_no_hold('machine.update.pinned')
    import om_orca_update
    resolved = pinned(kit)
    with om_orca_update.management():
        om_orca_update.lifecycle_guard()
        state, out = capture(['systemctl', 'is-active', ORCA_UNIT])
        if not inspectable(state, out):
            raise ValueError('Orca state cannot be inspected; no tools installed.')
        if state == 0:
            raise ValueError('Orca is running. Drain and stop it before installing provider binaries.')
        _install_user_tools(resolved, kit, pinned=True)
        with update_progress('Pod'):
            install_pod(json.loads((kit / 'templates/toolchain.json').read_text()))
        if not (om_orca_update.ROOT / 'current').exists():
            tools = resolved['tools']
            om_orca_update.install_pinned_release(tools['orca'], tools['orca_sha256'], tools['orca_size'])
        rows = _verified_versions(kit, resolved)
        atomic(LOCK, json.dumps({'schema_version': 1, 'updated_at': iso_now().isoformat(),
                                  'versions': {name: row['installed'] for name, row in rows.items()},
                                  'arch_packages': package_versions(),
                                  'arch_transaction': 'bootstrap (reviewed pins)',
                                  'rebuild_release_pending': False}, indent=2) + '\n', 0o644)
    echo('✓ Pinned developer tools installed; machine lock written.')
    return resolved


def note_release():
    """Record the installed release in the machine lock, if there is one to update.

    The kit moves by `update apply`, which is not a maintenance run, so a lock written by
    the last maintenance would name an older kit and read as drift after every release
    until the next one.

    The version is read back from the installed tree rather than taken from the release
    being applied, because a release whose changes are all outside `kit/` — a VERSION and
    changelog bump, say — promotes no source at all. Recording what was *intended* there
    would leave the lock naming a release the machine is not running, which is the exact
    permanent drift this is here to end.

    Only an existing `kit` entry is touched. Nothing here observed a tool, so nothing here
    may claim one; a machine with no lock has never had maintenance, and inventing one
    would assert an Arch transaction that never happened; and an edge lock records no
    versions at all, so it has no kit entry to correct.
    """
    import om_kit
    installed = om_kit.installed_release()
    if installed['state'] != 'ok' or not installed['version']:
        return False
    try:
        if not LOCK.is_file():
            return False
        data = json.loads(LOCK.read_text())
        if data.get('schema_version') != 1 or not isinstance(data.get('versions'), dict):
            return False
        if 'kit' not in data['versions'] or data['versions']['kit'] == installed['version']:
            return False
        data['versions']['kit'] = installed['version']
        atomic(LOCK, json.dumps(data, indent=2) + '\n', 0o644)
        return True
    except (OSError, ValueError, TypeError):
        return False


def _verified_versions(kit, resolved, scope=ALL):
    """Read back every pinned tool and hold the selected parts to what they installed."""
    import om_kit, om_toolchain
    # The lock records what this machine runs, so the kit entry comes from the installed
    # tree's own record, never from the checkout's VERSION: a release-only update must not
    # look like kit drift at the next comparison.
    installed = om_kit.installed_release()
    if installed['state'] != 'ok':
        raise ValueError('The installed release cannot be identified (' + installed['state']
                         + (': ' + installed['detail'] if installed['detail'] else '')
                         + '); refusing to write a machine lock that cannot name the kit it locks.')
    # After an install every tool is run once, not only read: files that look right are not a
    # working tool (a missing platform binary, an engine the node cannot run). OM Hermes's typed step runs
    # with no new privileges, where this process runs no owner code: there the same executing observations
    # run in CE's confined owner unit (no network, its own PIDs and terminal, no capabilities), and only its
    # checked answer counts. Files never stand in for a run (SEAL #97 R10).
    restricted = om_toolchain._restricted()
    observed = None
    if restricted and SYSTEM in scope:
        import om_maintenance_inputs
        try:
            observed = om_maintenance_inputs.verified_launchers(kit, om_toolchain.EXECUTED)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            raise ValueError('The tools could not be run after the install: ' + str(error)[:240]) from None
    rows = {row['tool']: row for row in om_toolchain.compare(
        kit, installed_kit=installed['version'], reviewed_kit=om_toolchain._kit_version(kit), execute=not restricted,
        observed=observed)}
    only = set(resolved.get('only') or ())
    unrelated = []

    def require(name, ok, message):
        """A selected (or full) run fails on its own tools; a tool nobody named is reported by name."""
        if ok:
            return
        if only and name not in only:
            unrelated.append(name + ': ' + message)
        else:
            raise ValueError(message)
    if SYSTEM in scope and only:
        # Every tool the run did not name holds the identity it had before the run (tool_snapshot), read again
        # from its files: a different version, a tool gone or one that can no longer be read is a change the
        # run made, named; a tool that is still there but does not run is reported below.
        before = resolved.get('before')
        if not isinstance(before, dict) or set(before) != {n for n in SNAPSHOT_TOOLS if n not in only}:
            raise ValueError('The tools nobody named were not read before the run; nothing can show they are unchanged.')
        after = tool_identities(sorted(before))
        for name in sorted(before):
            now = after[name]
            if before[name] is None and now['state'] == 'missing':
                continue
            if now['state'] == 'present' and now['value'] == before[name]:
                continue
            was = 'absent' if before[name] is None else str(before[name])
            is_ = (str(now['value']) if now['state'] == 'present' else 'absent' if now['state'] == 'missing'
                   else 'unreadable (' + now['reason'][:80] + ')')
            raise ValueError(name + ' was not selected but changed from ' + was + ' to ' + is_
                             + '; an --only run must leave it unchanged.')
    if SYSTEM in scope:
        npm_names = {'pnpm': 'pnpm', '@openai/codex': 'codex',
                     'vercel': 'vercel', 'neonctl': 'neonctl'}
        for package, expected in resolved['tools'].get('npm', {}).items():
            name = npm_names[package]
            if rows[name]['installed'] == expected:
                continue
            if only and name not in only:
                raise ValueError(name + ' was not selected but now reports ' + str(rows[name]['installed'])
                                 + ' instead of ' + expected + '; an --only run must leave it unchanged.')
            raise ValueError(package + ' did not report selected version ' + expected)
        if only & set(NPM_NAMES):
            # Naming an npm tool installs CE's lock and switches every npm launcher to it (install_npm_locked): a
            # launcher still running a package from elsewhere was not moved, whatever version it reports, and the
            # `update pins` refusal this run is the remedy for would remain.
            stray = sorted(npm_outside_lock())
            if stray:
                raise ValueError(', '.join(stray) + (' still runs' if len(stray) == 1 else ' still run')
                                 + ' from outside OS\'s lock after the install.')
        if 'oh_my_zsh' in resolved['tools'] and rows['oh-my-zsh']['installed'] != resolved['tools']['oh_my_zsh']:
            raise ValueError('Oh My Zsh commit differs after checkout.')
        for name in ('claude', 'agy', 'node'):
            require(name, bool(rows[name]['installed']), name + ' installed version cannot be inspected.')
        for name in ('claude', 'agy'):
            if resolved.get('only') and name in resolved['tools'] and rows[name]['installed'] != resolved['tools'][name]:
                raise ValueError(name + ' did not report selected version ' + str(resolved['tools'][name]))
        for name in ('claude', 'agy', 'pnpm', 'codex', 'vercel', 'neonctl'):
            require(name, rows[name].get('source') == 'executable',
                    name + ' did not run after its install: ' + str(rows[name].get('reason') or '')[:160])
        done = (resolved.get('hermes_result') or {}).get('action') == 'activated'
        if done and 'hermes' in rows:
            import om_hermes_paths
            if rows['hermes']['installed'] != om_hermes_paths.identity(resolved['hermes']['pin']):
                raise ValueError('Hermes installed release differs after its update.')
    if ORCA in scope and rows['orca']['installed'] != resolved['tools']['orca']:
        raise ValueError('Orca installed release differs after update.')
    resolved['unrelated'] = unrelated
    return rows


# The lock entries and pins each part owns. A part never rewrites another part's entry:
# a system-only run left Orca alone, so it has nothing new to say about it.
SYSTEM_TOOLS = ('kit', 'oh-my-zsh', 'claude', 'junie', 'agy', 'pnpm', 'codex', 'vercel',
                'neonctl', 'node', 'hermes')
ORCA_TOOLS = ('orca',)


def record_tool_version(name, version) -> bool:
    """One entry of the machine lock, after a CE update that ran outside this module (native Orca or Hermes
    activation). Nothing else in the lock changes, and without a lock
    nothing is written: the first maintenance writes it whole. True when the entry changed."""
    previous = _read_lock()
    if not previous or not version or previous['versions'].get(name) == version:
        return False
    atomic(LOCK, json.dumps(dict(previous, versions=dict(previous['versions'], **{name: version})), indent=2) + '\n',
           0o644)
    return True


def _read_lock():
    """The current machine lock, or None when there is none or it cannot be trusted."""
    try:
        data = json.loads(LOCK.read_text()) if LOCK.is_file() else None
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get('schema_version') != 1 \
            or not isinstance(data.get('versions'), dict):
        return None
    return data


def _verified_pins(rows, resolved, scope):
    """{path into toolchain.json: the value this machine verifiably runs}, for the parts run.

    The one map from a maintenance part to the reviewed pins it owns. The candidate is built
    from it, and `omctl host update pins` writes exactly these paths and no others.
    """
    out = {}
    # An `--only` run owns its named tools' pins alone, and reads nothing else: a tool it did not name may be
    # proven absent (R4319 F2: an absent node failed a Hermes-only run here).
    named = only_pin_paths(resolved['only']) if resolved.get('only') else None

    def put(path, value):
        if named is None or path in named:
            out[path] = value()
    if SYSTEM in scope:
        for package, version in resolved['tools'].get('npm', {}).items():
            put(('npm_packages', package), lambda version=version: version)
        put(('oh_my_zsh', 'commit'), lambda: rows['oh-my-zsh']['installed'])
        put(('claude',), lambda: rows['claude']['installed'])
        put(('agy',), lambda: rows['agy']['installed'])
        # The digests this run installed and verified travel with their versions.
        for key in ('claude_sha256', 'agy_url', 'agy_sha512', 'agy_sha256'):
            if resolved['tools'].get(key):
                put((key,), lambda key=key: resolved['tools'][key])
        put(('pnpm',), lambda: rows['pnpm']['installed'])
        put(('node_major',), lambda: int(rows['node']['installed']))
        if (named is None or ('hermes',) in named) and rows.get('hermes', {}).get('installed') \
                and rows['hermes'].get('reviewed'):
            # The whole pin, from the installed release's own marker, and only when it is newer
            # than the reviewed one: an older current beside a staged pin is no candidate.
            import om_hermes_update, om_toolchain
            try:
                newer = om_toolchain.version_order(rows['hermes']['installed'], rows['hermes']['reviewed'], 'hermes') > 0
            except ValueError:
                newer = False
            if newer:
                out[('hermes',)] = om_hermes_update.installed_pin()
    if ORCA in scope:
        out[('orca',)] = rows['orca']['installed']
    return out


def only_pin_paths(only) -> set:
    """The toolchain.json paths an `--only` run owns: its named tools' pins and nothing else."""
    paths = set()
    for name in only:
        if name == 'claude':
            paths |= {('claude',), ('claude_sha256',)}
        elif name == 'junie':
            paths |= {('junie_build',), ('junie_sha256',)}
        elif name == 'agy':
            paths |= {('agy',), ('agy_url',), ('agy_sha512',), ('agy_sha256',)}
        elif name == 'oh-my-zsh':
            paths.add(('oh_my_zsh', 'commit'))
        elif name in NPM_NAMES:
            paths.add(('npm_packages', NPM_NAMES[name]))
            if name == 'pnpm':
                paths.add(('pnpm',))
        elif name == 'hermes':
            paths.add(('hermes',))
    return paths


def with_pins(doc, pins):
    """A copy of `doc` with each candidate pin written at its path; nothing else changes."""
    out = copy.deepcopy(doc)
    for pin in pins:
        *parents, leaf = pin['path']
        target = out
        for key in parents:
            target = target.setdefault(key, {})
        target[leaf] = pin['candidate']
    return out


def pin_label(path) -> str:
    """How a pin is named to a person: the tool, not the JSON path."""
    path = tuple(path)
    named = {('oh_my_zsh', 'commit'): 'oh-my-zsh', ('junie_build',): 'junie', ('node_major',): 'node',
             ('npm_packages', '@openai/codex'): 'codex'}
    return named.get(path, path[-1])


def candidate_id(pins) -> str:
    return hashlib.sha256(json.dumps(pins, sort_keys=True).encode()).hexdigest()[:12]


def reviewed_pins(kit=None):
    """The reviewed pins of the installed release: what the machine is measured against,
    and what a candidate has to be carried by before it counts as released.

    `kit` is the fallback for a tree with no installed release yet; maintenance only runs
    after a release apply promoted the same files, so the two agree whenever it matters."""
    import om_kit
    installed = om_kit.INSTALLED / 'templates/toolchain.json'
    if installed.is_file() or kit is None:
        return json.loads(installed.read_text())
    return json.loads((pathlib.Path(kit) / 'templates/toolchain.json').read_text())


def _record_versions(kit, rows, resolved, scope=ALL):
    """Write the machine lock and record the candidate pins, for the selected parts only.

    Entries owned by a part that did not run are carried over from the previous lock. A
    lock that never had such an entry takes the value the comparison just read, which is a
    fact about the machine either way.

    Nothing in the Git checkout is written: a tracked file changed by maintenance is how a
    later release update came to be refused as a dirty checkout. The candidate lives in
    PENDING, root-owned, as the verified value and the reviewed value it replaces for each
    pin that differs, so it can be applied to whatever main has become by then.
    """
    import om_kit
    reviewed = reviewed_pins(kit)
    # A value nothing could read is never proposed: writing it would pin `null`.
    previous_candidate = refreshable_candidate()
    pins = [{'path': list(path), 'reviewed': pin_value(reviewed, path), 'candidate': value}
            for path, value in _verified_pins(rows, resolved, scope).items()
            if value is not None and pin_value(reviewed, path) != value]
    # A scoped run only replaces its own observations. Keep unresolved pins for the other part, and for an
    # `--only` run every pin of a tool it did not name.
    named = only_pin_paths(resolved['only']) if resolved.get('only') else None
    for pin in (previous_candidate or {}).get('pins', []):
        part = ORCA if pin['path'] == ['orca'] else SYSTEM
        other = part not in scope or (named is not None and tuple(pin['path']) not in named)
        if other and pin_value(reviewed, pin['path']) == pin['reviewed']:
            pins.append(pin)
    pins.sort(key=lambda pin: tuple(pin['path']))
    previous = _read_lock() or {}
    kept = previous.get('versions', {})
    owned = (SYSTEM_TOOLS if SYSTEM in scope else ()) + (ORCA_TOOLS if ORCA in scope else ())
    if resolved.get('only'):
        owned = ('kit', *resolved['only'])            # a part never rewrites another tool's entry
    versions = {name: (row['installed'] if name in owned or name not in kept else kept[name])
                for name, row in rows.items()}
    import om_toolchain
    for name, row in rows.items():
        # An unanswered probe never overwrites a recorded fact, and never records a null.
        if versions.get(name) is None and row.get('verdict') != om_toolchain.MISSING:
            if name in kept and kept[name] is not None:
                versions[name] = kept[name]
            else:
                versions.pop(name, None)
    if SYSTEM not in scope:
        versions['kit'] = rows['kit']['installed']      # always the installed release's own record
    if versions.get('junie') is None:
        versions.pop('junie', None)
    if versions.get('hermes') is None:
        # Hermes is optional: a machine without it records nothing, rather than a null that
        # every later comparison would read as a missing tool.
        versions.pop('hermes', None)
    lock = {'schema_version': 1, 'updated_at': iso_now().isoformat(),
            'versions': versions,
            'arch_packages': (package_versions() if SYSTEM in scope and not resolved.get('only')
                              else previous.get('arch_packages', {})),
            'arch_transaction': ('pacman -Syu --needed' if SYSTEM in scope and not resolved.get('only')
                                 else previous.get('arch_transaction')),
            'scope': scope_name(scope),
            **({'only': resolved['only']} if resolved.get('only') else {}),
            'rebuild_release_pending': bool(pins)}
    atomic(LOCK, json.dumps(lock, indent=2) + '\n', 0o644)
    if pins:
        installed = om_kit.installed_release()
        atomic(PENDING, json.dumps({'schema_version': 2, 'id': candidate_id(pins),
                                    'created_at': lock['updated_at'], 'scope': scope_name(scope),
                                    'installed_release': installed.get('version'),
                                    'installed_commit': installed.get('source_commit'),
                                    'pins': pins}, indent=2) + '\n', 0o644)
    else:
        PENDING.unlink(missing_ok=True)


def read_candidate():
    """The recorded candidate, or None when there is none.

    A record that exists but cannot be read comes back as a dict without pins, never as
    None: an unreadable candidate is pending, not absent."""
    if not PENDING.exists():
        return None
    try:
        data = json.loads(PENDING.read_text())
    except (OSError, ValueError) as e:
        return {'schema_version': None, 'detail': 'unreadable: ' + type(e).__name__}
    return data if isinstance(data, dict) else {'schema_version': None, 'detail': 'not an object'}


def refreshable_candidate():
    """Valid historical observations may be refreshed; corrupt history is never erased silently."""
    record = read_candidate()
    if record is None:
        return None
    pins = record.get('pins')
    if record.get('schema_version') != 2 or not isinstance(pins, list) or not pins or not all(
            isinstance(p, dict) and isinstance(p.get('path'), list) and p['path']
            and all(isinstance(k, str) and k for k in p['path'])
            and 'reviewed' in p and 'candidate' in p for p in pins):
        raise ValueError('Cannot refresh unreadable maintenance observations at ' + str(PENDING)
                         + '. Inspect and preserve the record before repairing it as root.')
    return record


def candidate_state(record=None, reviewed=None) -> dict | None:
    """Each recorded pin against the installed reviewed release, or None with no candidate.

    A pin is `released` when the release carries the candidate value, `superseded` when it
    carries a value that is neither (review chose another version), and `pending` while it
    still holds the value the candidate replaced. Anything that cannot be read is pending:
    a VERSION change or a clean checkout proves nothing about the pins, which is how a
    candidate was cleared by a release that never carried it.
    """
    record = read_candidate() if record is None else record
    if record is None:
        return None
    pins = record.get('pins') if record.get('schema_version') == 2 else None
    if not isinstance(pins, list) or not pins:
        return {'record': record, 'pins': [], 'pending': True,
                'detail': 'the candidate record cannot be read (' + str(record.get('detail') or 'no pins') + ')'}
    try:
        reviewed = reviewed_pins() if reviewed is None else reviewed
    except (OSError, ValueError) as e:
        return {'record': record, 'pins': pins, 'pending': True,
                'detail': 'the installed reviewed pins cannot be read (' + type(e).__name__ + ')'}
    judged = []
    for pin in pins:
        now = pin_value(reviewed, pin.get('path') or ())
        state = ('released' if now == pin.get('candidate') else
                 'pending' if now == pin.get('reviewed') or now is None else 'superseded')
        judged.append({**pin, 'installed_reviewed': now, 'state': state})
    return {'record': record, 'pins': judged, 'pending': any(p['state'] == 'pending' for p in judged),
            'detail': None}


def describe_candidate(state) -> str:
    """The pending pins in one line: tool reviewed -> candidate, ..."""
    pins = [p for p in (state or {}).get('pins', []) if p.get('state', 'pending') == 'pending']
    if not pins:
        return (state or {}).get('detail') or ''
    # pnpm is pinned twice (the tool and its npm package), and says the same thing both times.
    return ', '.join(dict.fromkeys(pin_label(p['path']) + ' ' + pin_display(p['reviewed']) + ' -> '
                                   + pin_display(p['candidate']) for p in pins))


def release_pending(clear=False):
    """Whether a machine-verified candidate still waits for a release that carries it.

    With `clear`, a candidate every pin of which is released or superseded is retired: the
    record is removed and the lock's flag reset. Only the release and maintenance
    transactions, which run as root, clear."""
    state = candidate_state()
    if state is None:
        return False
    if state['pending']:
        return True
    if clear:
        try:
            if LOCK.is_file():
                data = json.loads(LOCK.read_text())
                if data.get('schema_version') != 1:
                    return True
                data['rebuild_release_pending'] = False
                atomic(LOCK, json.dumps(data, indent=2) + '\n', 0o644)
            PENDING.unlink()
        except (OSError, ValueError, TypeError):
            return True
    return False


def package_versions(names=()):
    rc, out = capture(['pacman', '-Q', *names], timeout=120)
    if rc:
        raise ValueError('Cannot verify installed Arch package versions.')
    found = dict(line.split(None, 1) for line in out.splitlines() if len(line.split(None, 1)) == 2)
    if names and set(found) != set(names):
        raise ValueError('Installed Arch package set differs from the requested role set.')
    return found


#: Set by OM Hermes's typed step for the run it starts: every record this run writes carries it, and the step
#: reads back only a record that does (SEAL #97 R10), never an older run's.
ATTEMPT_ENV = 'OM_UPDATE_ATTEMPT'


def record_phase(role, phase, error_type=None, detail=None, scope=None, failed_phase=None, only=None, warnings=None,
                 unchanged=False, step_seconds=None):
    """The machine update's status record. A failure names which part failed: version discovery, preflight,
    the install itself, or the read-back verification. A governed run's record names its operation and
    attempt; an accepted run that changed nothing says so (`unchanged`)."""
    data = {'schema_version': 1, 'role': role, 'phase': phase,
            'updated_at': iso_now().isoformat()}
    attempt, operation = os.environ.get(ATTEMPT_ENV, ''), os.environ.get('OM_ADMIN_OPERATION', '')
    if re.fullmatch(r'[0-9a-f]{32}', attempt):
        data['attempt'] = attempt
    if re.fullmatch(r'op-[0-9a-f]{12}', operation):
        data['operation'] = operation
    if scope is not None:
        data['scope'] = scope_name(scope)
    if failed_phase:
        data['failed_phase'] = failed_phase
    if only:
        data['only'] = sorted(only)
    if unchanged:
        data['unchanged'] = True
    if warnings:
        from om_redact import sanitize
        data['warnings'] = [sanitize(str(w))[0][:240] for w in list(warnings)[:8]]
    if isinstance(step_seconds, dict) and step_seconds:
        data['step_seconds'] = {k: round(float(v), 1) for k, v in step_seconds.items() if isinstance(v, (int, float))}
    if error_type:
        data['error_type'] = error_type
    if detail:
        from om_redact import sanitize
        data['detail'] = sanitize(str(detail))[0][:240]
    atomic(STATE, json.dumps(data, indent=2) + '\n', 0o644)


def _installed_tools(kit) -> dict:
    """{tool: installed version} as the toolchain reads it, without running anything."""
    import om_kit, om_toolchain
    return {r['tool']: r['installed'] for r in om_toolchain.compare(kit, installed_kit=om_kit.installed_release()['version'])}


def only_changes(kit, resolved) -> list:
    """[(tool, installed, selected)] for an `--only` plan, in the order the tools were named."""
    installed, tools = _installed_tools(kit), resolved['tools']
    target = {'claude': tools.get('claude'), 'junie': tools.get('junie'), 'agy': tools.get('agy'), 'oh-my-zsh': tools.get('oh_my_zsh'),
              **{name: tools.get('npm', {}).get(package) for name, package in NPM_NAMES.items()}}
    hermes = (resolved.get('hermes') or {}).get('pin')
    if hermes:
        import om_hermes_paths
        target['hermes'] = om_hermes_paths.identity(hermes)    # as the toolchain row reads it: tag+commit
    return [(name, installed.get(name), target.get(name)) for name in resolved['only']]


def relocked_lines(resolved) -> list:
    """Tools nobody named that keep their running version but move into CE's lock, and an incomplete tree's
    rebuild: shown, never silent."""
    repair = resolved.get('repair')
    lines = [repair + '; it is rebuilt from a fresh lock at these versions, so the dependencies of tools nobody '
             'named may be resolved again'] if repair else []
    return lines + [name + ' ' + version + ' kept; ' + ('it moves into the rebuilt tree' if repair else
                    'it runs from outside OS\'s lock and moves into it') + ' at that same version'
                    for name, version in sorted((resolved.get('relocked') or {}).items())]


def agy_reinstall(resolved) -> str | None:
    tools = resolved['tools']
    if 'agy' not in resolved['only'] or not tools.get('agy'):
        return None
    if tools.get('agy_sha256'):
        return 'reviewed tarball'
    if legacy_agy_version() == tools['agy']:
        return 'published tarball'
    return None


def only_lines(kit, resolved) -> list:
    """One line per named tool: its move, or that it is already the newest, and whether it still moves into
    CE's lock at that version."""
    relinked = set(resolved.get('relinked') or ())
    reinstall = agy_reinstall(resolved)
    return [name + ' ' + str(was) + (f' (reinstall from the {reinstall})'
                                     if name == 'agy' and reinstall else
                                     ' -> ' + str(to) if was != to else
                                     ' (already the newest; it runs from outside OS\'s lock and moves into it at that '
                                     'same version)' if name in relinked else ' (already the newest)')
            for name, was, to in only_changes(kit, resolved)]


def render_only_plan(kit, role, only) -> str:
    resolved = plan(kit, role, strict=False, scope=frozenset({SYSTEM}), only=only)
    if resolved.get('blocked'):
        return 'Cannot look up ' + ', '.join(sorted(only)) + ': ' + '; '.join(resolved['blocked'].values())
    lines = only_lines(kit, resolved)
    kept = relocked_lines(resolved)
    return ('Update only these tools, nothing else:\n  ' + '\n  '.join(lines)
            + ('\nEvery other tool stays as it runs now:\n  ' + '\n  '.join(kept) if kept else ''))


def apply_tools(kit, role, only) -> int:
    """`sudo omctl host update apply --only TOOLS`: just those developer tools, at their newest, with this
    release's own installers (4.1.9).

    No release part and no Arch transaction: the developer tools all live in the owner's home, and OS
    Hermes runs from /opt/om-hermes as its own account. New Orca sessions resolve the owner tools;
    the lock and the pin candidate record the named tools. Named, Hermes is built side by side and activated
    exactly as --system does it (4.3.19). Under Hermes's approved inputs the plan is the approved one."""
    if role != 'dev':
        raise ValueError(f'Only {DEV_HOST} has developer tools.')
    if set(only) == {'junie'}:
        return skip_junie()
    if 'junie' in only:
        skip_junie()
        only = frozenset(only) - {'junie'}
    import om_hold
    om_hold.assert_no_hold('machine.update.tools')
    import om_orca_update
    system = frozenset({SYSTEM})
    with om_orca_update.management():
        om_hold.assert_no_hold('machine.update.tools')
        # Inside the lock that releases and maintenance take: what is installed cannot move under the plan, and
        # this run's record is the only one written. Every exit from here on records its own outcome.
        record_phase(role, 'started', scope=system, only=only)
        stage = 'preflight'
        try:
            om_orca_update.lifecycle_guard()      # an unfinished Orca update refuses before any tool changes
            stage = 'discovery'                   # nothing was installed, so it is not an install failure
            resolved = plan(kit, role, strict=True, scope=system, only=only)
            stage = 'preflight'
            moves = only_changes(kit, resolved)
            repair_agy = agy_reinstall(resolved)
            if all(was == to for _, was, to in moves) and not resolved.get('relocked') and not resolved.get('repair') \
                    and not resolved.get('relinked') and not repair_agy:
                record_phase(role, 'accepted', scope=system, only=only, unchanged=True)
                echo('Already the newest: ' + ', '.join(name + ' ' + str(to) for name, _, to in moves) + '. Nothing changed.')
                return 0
            changed = [name + ' ' + str(was) + ' -> ' + str(to) for name, was, to in moves if was != to]
            if repair_agy:
                echo('Reinstalling agy ' + resolved['tools']['agy'] + ' from the ' + repair_agy + '.')
            if changed or not repair_agy:
                echo(('Updating ' + ', '.join(changed) + '. Nothing else changes.') if changed else
                 'Already the newest: ' + ', '.join(name + ' ' + str(to) for name, _, to in moves) + '.')
            for name in resolved.get('relinked') or ():
                echo('  ' + name + ' runs from outside OS\'s lock and moves into it at that same version')
            for line in relocked_lines(resolved):
                echo('  ' + line)
            # What every tool the run did not name is now; verification holds them to it.
            resolved['before'] = tool_snapshot(only)
            om_hold.assert_no_hold('machine.update.tools')
        except BaseException as error:
            record_phase(role, 'failed', type(error).__name__, error, scope=system, failed_phase=stage, only=only)
            raise
        _apply_locked(kit, role, resolved, system, started=True)
    return 0


def apply(kit, role, resolved, scope=ALL, *, deferred_units=()):
    scope = for_role(scope, role)
    if not scope:
        raise ValueError('No maintenance part selected; nothing to do.')
    if role != 'dev':
        raise ValueError('Maintenance is available on the development host only.')
    import om_hold
    om_hold.assert_no_hold('machine.update')
    import om_orca_update
    import om_orca_resume
    import om_orca_window
    host_operation = om_orca_window.command_id() if ORCA in scope else None
    with om_orca_update.management(), om_orca_resume.batch(host_operation=host_operation):
        return _apply_locked(kit, role, resolved, scope, deferred_units=deferred_units)


def _orca_state():
    """True when Orca runs, False when it does not; an unanswerable probe refuses."""
    state, out = capture(['systemctl', 'is-active', ORCA_UNIT])
    if not inspectable(state, out):
        raise ValueError('Orca state cannot be inspected; nothing was changed.')
    return state == 0


def _apply_locked(kit, role, resolved, scope, started=False, *, deferred_units=()):
    if role == 'dev' and not started:
        import om_hold
        om_hold.assert_no_hold('machine.update')
    stage = {'part': 'install', 't0': time.monotonic(), 'steps': {}}
    only = (resolved or {}).get('only')

    def phase(name, *a):
        record_phase(role, name, *a, scope=scope, failed_phase=stage['part'] if name == 'failed' else None,
                     only=only, step_seconds=stage['steps'] or None)
    if not started:
        phase('started')
    if role == 'dev' and not resolved_for(resolved, scope):
        blocked = '; '.join(k + ': ' + v for k, v in sorted((resolved or {}).get('blocked', {}).items()))
        stage['part'] = 'discovery'
        phase('failed', 'ValueError', 'latest-version discovery incomplete: ' + (blocked or 'missing versions'))
        raise ValueError('Latest-version discovery is incomplete' + (' (' + blocked + ')' if blocked else '')
                         + '; nothing was changed.'
                         + (' Run --system to update Arch and the tools alone.'
                            if ORCA in (resolved or {}).get('blocked', {}) and SYSTEM in scope else ''))
    stage['part'] = 'preflight'
    try:
        running = _preflight(kit, role, resolved, scope)
    except BaseException as error:
        phase('failed', type(error).__name__, error)
        raise
    phase('preflight-passed')
    if role != 'dev':
        raise ValueError('Maintenance is available on the development host only.')
    stage['part'] = 'install'
    try:
        if SYSTEM in scope:
            stage['steps']['pre_pacman_s'] = round(time.monotonic() - stage['t0'], 1)
            _apply_system(kit, resolved, scope, running, phase, step_seconds=stage['steps'])
        if ORCA in scope:
            _apply_orca(kit, resolved, running and SYSTEM not in scope, phase)
        stage['part'] = 'verify'
        t_ver = time.monotonic()
        rows = _verified_versions(kit, resolved, scope)
        _record_versions(kit, rows, resolved, scope)
        stage['steps']['verify_s'] = round(time.monotonic() - t_ver, 1)
    except BaseException as error:
        if isinstance(error, DiscoveryError):
            stage['part'] = 'discovery'      # the lock was resolved here, and could not be
        phase('failed', type(error).__name__, error)
        raise
    record_phase(role, 'deferred' if deferred_units else 'accepted', scope=scope, only=only,
                 detail='Required service enablement deferred: ' + ', '.join(deferred_units) if deferred_units else None,
                 warnings=list(resolved.get('unrelated') or ()), step_seconds=stage['steps'])
    _accepted_report(scope, resolved, deferred_units=deferred_units)


def _preflight(kit, role, resolved, scope):
    """Every check and question before the first change; returns whether Orca is to be stopped. A failure
    here is recorded as preflight: nothing was changed."""
    refreshable_candidate()  # Diagnose unreadable history before any maintenance mutation.
    if role == 'dev':
        if ORCA in scope:
            # Refused from inside Orca or a worker before anything moves: the Orca updater
            # would refuse there anyway, after the system part had already run.
            import om_orca_update
            om_orca_update.owner_admin()
        # Asked before pacman rather than after it: maintenance ends by writing a lock naming
        # the installed kit, and discovering it cannot be named only at that point would leave
        # a transacted machine with no record of what it runs.
        import om_kit
        installed = om_kit.installed_release()
        if installed['state'] != 'ok':
            raise ValueError('The installed release cannot be identified (' + installed['state']
                             + '); no package transaction started. Install a release first.')
    from om_network import query
    if not query()['healthy']:
        raise ValueError('DNS preflight failed; no package transaction started.')
    if role != 'dev':
        return False
    # One DRAINED for the whole run, asked before anything else changes. The system part
    # alone never stops Orca, so it never asks, and never even looks at the service.
    running = _orca_state() if ORCA in scope else False
    if running:
        confirm('Updating Orca ends live Orca terminals and agents. Confirm jobs are drained.', 'DRAINED')
        import om_orca_window
        om_orca_window.remember_run_drained('host update apply')     # its Orca windows carry this decision
    if SYSTEM in scope and not resolved.get('only'):     # `apply --only` is itself the decision
        confirm('Full Arch package transaction on ' + role + '. Review package prompts.', 'PACKAGES')
    if running:
        # Only once every question is answered: a declined PACKAGES must not leave the drain
        # approved for anything else this process does. The one approval then covers the
        # activation and the Orca updater's own restart.
        authorize('DRAINED')
    return running


def _accepted_report(scope, resolved, *, deferred_units=()):
    if SYSTEM in scope and not resolved.get('only'):
        echo('Junie unchanged: ' + JUNIE_SKIP + '.')
    if deferred_units:
        echo('⚠ Machine maintenance pending required service enablement: ' + ', '.join(deferred_units) + '.')
        return
    if resolved.get('only'):
        echo('✓ ' + ', '.join(resolved['only']) + ' installed and verified'
             + '.')
        if (resolved.get('hermes_result') or {}).get('action') == 'staged':
            echo('  ' + str(resolved['hermes_result'].get('detail')))
        for problem in resolved.get('unrelated') or ():
            echo('  Not selected and left unchanged, but not working: ' + problem)
        if PENDING.exists():
            echo('Pin candidate: ' + describe_candidate(candidate_state()) + '. Publication is pending the pull request workflow.')
        return
    echo('✓ Machine maintenance complete (' + scope_name(scope) + '). The Git checkout was not changed.')
    if PENDING.exists():
        echo('Candidate pins recorded in ' + str(PENDING) + ': ' + describe_candidate(candidate_state())
             + '. Publication is pending the pull request workflow.')
    if ORCA not in scope:
        echo('Orca kept running. Its sessions still use the libraries they loaded before the upgrade; '
              'restart Orca when convenient with ' + RESTART_ORCA + ' (asks DRAINED), '
              'or update it with sudo omctl host update apply --orca.')
    if SYSTEM in scope and reboot_pending():
        echo(REBOOT_HINT)


def _apply_system(kit, resolved, scope, running, phase, *, step_seconds=None):
    """Arch and the developer tools. With the Orca part, today's order: Orca is stopped
    for the transaction and started again before its own update. Alone, Orca keeps
    running; new sessions use the updated owner commands."""
    import om_hold
    om_hold.assert_no_hold('machine.update.system')
    window = None
    if running:
        import om_orca_window
        phase('stopping-orca')
        # Under the run's one DRAINED: a session-ending stop, recorded as an Orca window.
        effect = om_orca_window.unit('stop', runner=run, timeout=90, window=lambda: om_orca_window.host_update_step(
            om_orca_window.run_drained('host update apply'), 'stop', 'host.update.orca-stop'))
        window = effect['window']
        import om_orca_update
        om_orca_update.stopped()
    try:
        if not resolved.get('only'):
            governed_boundary(); phase('arch-transaction'); t_pac = time.monotonic()
            with update_progress('pacman (dev)'):
                run(approved_pacman(kit, resolved), timeout=None)
            if isinstance(step_seconds, dict): step_seconds['pacman_s'] = round(time.monotonic() - t_pac, 1)
        if _names_developer_tools(resolved):
            # Hermes alone is no developer tool: no npm or pnpm folders (R4319 F1).
            governed_boundary(); phase('user-tools'); t_tools = time.monotonic()
            _install_user_tools(resolved, kit)
            if isinstance(step_seconds, dict): step_seconds['user_tools_s'] = round(time.monotonic() - t_tools, 1)
    except BaseException:
        if running:
            import om_orca
            import om_orca_resume
            try:
                with om_orca.management():
                    om_orca.activate_now('start', window=window)
            except BaseException:
                om_orca_resume.hold_owed('system_recovery_unverified')
        raise
    if running:
        import om_orca
        phase('starting-orca')
        with om_orca.management():
            om_orca.activate_now('start', window=window)       # the stop's after_runtime
    # After Orca is back: a Hermes build never lengthens an Orca stop under --all.
    t_h = time.monotonic(); _apply_hermes(resolved, phase)
    if isinstance(step_seconds, dict): step_seconds['hermes_s'] = round(time.monotonic() - t_h, 1)


def _names_developer_tools(resolved) -> bool:
    """Whether a run installs developer tools: a full run, or a selection naming one besides hermes."""
    return not resolved.get('only') or bool(set(resolved['only']) - {'hermes'})


def _apply_hermes(resolved, phase):
    """The newest verified stable Hermes, side by side. Hermes is the only service --system
    may restart, and only when a new runtime needs activation. Its failure is reported and
    rolled back by its own transaction; it never fails the rest of a full run. Named with --only, Hermes is what
    the run is for: a Hermes that is not updated fails the run, after its own transaction kept or restored the
    previous runtime."""
    plan = resolved.get('hermes')
    named = 'hermes' in (resolved.get('only') or ())
    if resolved.get('only') and not named:
        return                         # a selected-tools run never touches Hermes unless it names it
    with update_progress('Hermes') as progress:
        if not plan or plan.get('action') != 'update':
            progress['result'] = (plan or {}).get('action', 'skipped')
            if plan and plan.get('action') == 'blocked':
                echo('Hermes not updated: ' + str(plan.get('detail')))
                if named:
                    raise ValueError('Hermes not updated: ' + str(plan.get('detail'))[:300])
            return
        governed_boundary()
        phase('hermes')
        import om_hermes_update
        try:
            resolved['hermes_result'] = om_hermes_update.system_update(plan)
        except Exception as error:      # a timeout included: Hermes never fails the rest of --system
            if named:
                raise
            progress['result'] = 'failed'
            resolved['hermes_result'] = {'action': 'failed', 'detail': (type(error).__name__ + ': ' + str(error))[:300]}
            echo('⚠ Hermes update failed; its own transaction kept or restored the previous runtime: ' + str(error)[:300])
            return
        progress['result'] = resolved['hermes_result'].get('action', 'unknown')
        if named and progress['result'] not in ('activated', 'restarted', 'staged'):
            raise ValueError('Hermes not updated: ' + str(resolved['hermes_result'].get('detail'))[:300])


def _apply_orca(kit, resolved, activate_pending, phase):
    """The Orca release, through the protected updater, under the run's one DRAINED.

    Staged policy is activated first: the updater refuses to run beside it, and it would
    otherwise take a second restart to load. A proved-stale marker is retired under the
    existing management lock instead, skipping a separate activation restart; policy
    verification errors during stale retirement propagate before activation with no
    restart fallback. A run that also did the system part has already started Orca on
    the staged policy, so there is nothing left to activate."""
    import om_hold
    om_hold.assert_no_hold('machine.update.orca')
    import om_orca, om_orca_update, om_orca_window
    if activate_pending and om_orca.pending():
        with om_orca.management():
            # Proved-stale policy verification errors propagate here with no restart fallback;
            # only non-stale pending markers take the separate activation restart below.
            retired = om_orca.retire_stale_pending()
            if retired['status'] == 'not_stale':
                phase('activating-policy')
                # Under the run's one DRAINED: a session-ending restart, recorded as an Orca window.
                om_orca.activate_now('restart', window=lambda: om_orca_window.host_update_step(
                    om_orca_window.run_drained('host update apply'), 'restart',
                    'host.update.orca-activate'))
    phase('orca-latest')
    result = om_orca_update.apply('host update apply')  # keep its journal, health check and rollback
    resolved['tools']['orca'] = result.get('version') or result['current']['version']


def lock_status(rows):
    if not LOCK.is_file():
        return {'status': 'NOT_TESTED', 'detail': 'No successful latest-version update has written a machine lock.'}
    try:
        data = json.loads(LOCK.read_text())
        if data.get('schema_version') != 1 or not isinstance(data.get('versions'), dict):
            raise ValueError('Invalid machine lock schema.')
        current = {r['tool']: r['installed'] for r in rows}
        verdict = {r['tool']: r.get('verdict') for r in rows}
        # Only values that were actually read can contradict the lock, with one exception: a
        # tool the comparison found genuinely absent contradicts a lock that records a version
        # for it. What is left — a probe that could not answer, and an entry naming a tool no
        # current release pins at all — is an unanswered question: not drift, and not a pass.
        import om_toolchain
        def gone(name):
            return verdict.get(name) == om_toolchain.MISSING
        # A tool the lock already records as absent is not drift when it is still absent.
        drift = sorted(name for name, version in data['versions'].items()
                       if (gone(name) and version is not None) or (current.get(name) is not None and current[name] != version))
        unreadable = sorted(name for name in data['versions']
                            if current.get(name) is None and not gone(name))
        if data.get('arch_packages'):
            packages = package_versions()
            drift.extend('arch:' + name for name in sorted(set(packages) | set(data['arch_packages']))
                         if packages.get(name) != data['arch_packages'].get(name))
    except (OSError, ValueError, TypeError, KeyError):
        return {'status': 'NOT_TESTED', 'detail': 'Machine lock cannot be inspected.'}
    return {'status': 'DRIFTED' if drift else 'PARTIAL' if unreadable else 'CURRENT',
            'drift': drift, 'unreadable': unreadable, 'updated_at': data.get('updated_at')}
