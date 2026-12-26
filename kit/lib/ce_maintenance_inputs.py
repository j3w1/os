"""Exact governed maintenance inputs and the native pacman pre-transaction check."""
import hashlib
import json
import math
import os
import pathlib
import re
import shlex
import signal
import stat
import sys
import subprocess
import time

if __name__ == '__main__':
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import ce_core as c

SYNC_DB = pathlib.Path('/var/lib/pacman/sync')
INPUT_ENV = 'CE_ADMIN_MAINTENANCE_INPUT'
INPUT_OWNER = 0
SNAPSHOTS = pathlib.Path('/var/cache/ce-dev/package-metadata')
LOCAL_DB = pathlib.Path('/var/lib/pacman/local')
PLAN_DIGEST_RE = re.compile(r'sha256:([0-9a-f]{64})\Z')
#: Maximum age of a persisted maintenance plan (2 hours: covers the 1-hour confirmation card TTL plus
#: planning-to-proposal and pre-execution lock wait headroom). Older plans fail closed with "plan again".
PLAN_MAX_AGE = 2 * 3600
PLAN_FUTURE_SKEW = 60


class PlanExpiredError(ValueError):
    """A persisted maintenance plan is older than PLAN_MAX_AGE."""


#: The owner unit that discovers tool versions: npm's cache and logs go to its private /tmp, since the
#: owner's home is read-only there.
TOOLS_ENV = ('npm_config_cache=/tmp/ce-npm-cache', 'npm_config_update_notifier=false', 'npm_config_fund=false',
             'npm_config_audit=false')
TOOLS_RUNTIME = 600
TOOLS_MEMORY_MAX = '1536M'
OWNER_MEMORY_MAX = '512M'
TOOLS_MARK = 'CE-TOOL-INPUTS '
TOOLS_PHASE_MARK = 'CE-TOOL-PHASE '
TOOLS_LOCK_PHASE = 'npm_lock'
#: The owner unit that runs the tools after a maintenance install, where this process may not (SEAL #97 R10):
#: no network at all, everything else as discovery.
VERSIONS_RUNTIME = 300
VERSIONS_MARK = 'CE-TOOL-VERSIONS '
ANSWER_LIMIT = 4 * 1024 * 1024


def tool_inputs(kit, only=None, *, on_phase=None) -> dict:
    """The exact tool versions and npm lock a maintenance run would install. Version discovery and lock
    resolution need the network and the owner's own npm, so this runs as the owner."""
    import ce_machine_update as mu
    resolved = mu.plan(kit, 'dev', strict=True, scope=frozenset({mu.SYSTEM}), only=only)
    found = {'resolved': resolved, 'npm_locked': None}
    if 'npm' in resolved['tools']:
        if on_phase is not None:
            on_phase(TOOLS_LOCK_PHASE)
        manifest, lock = mu.resolve_npm_lock(resolved['tools']['npm'], mu.base_npm_lock(resolved))
        found['npm_locked'] = {'manifest': manifest, 'lock': lock}
    return found


def confinement() -> dict:
    """The process boundary this unit actually has, read from inside it: its invocation, its user, its PID in
    its own namespace, its no-new-privileges flag and capability sets, its terminal devices and its network
    interfaces. The root side requires each value (checked_confinement); unit properties alone prove nothing."""
    import socket
    status = {}
    for line in pathlib.Path('/proc/self/status').read_text().splitlines():
        key, _, value = line.partition(':')
        status[key] = value.strip()
    try:
        pts = sorted(os.listdir('/dev/pts'))
    except OSError as error:
        pts = ['unreadable: ' + type(error).__name__]
    return {'invocation': os.environ.get('INVOCATION_ID'), 'uid': os.getuid(), 'euid': os.geteuid(),
            'pid': os.getpid(), 'no_new_privs': status.get('NoNewPrivs'),
            'caps': {k: status.get(k) for k in CAPS}, 'pts': pts,
            'interfaces': sorted(name for _, name in socket.if_nameindex())}


CAPS = ('CapInh', 'CapPrm', 'CapEff', 'CapBnd', 'CapAmb')
NO_CAPS = '0000000000000000'
CONFINEMENT_KEYS = {'invocation', 'uid', 'euid', 'pid', 'no_new_privs', 'caps', 'pts', 'interfaces'}


def owner_uid() -> int:
    return c.uidgid()[0]


def checked_confinement(found, *, network) -> dict:
    """The unit's own report of its boundary, accepted only when it is the boundary CE built: a systemd
    invocation, the owner's user, PID 1 of a private PID namespace, no new privileges, every capability set
    empty, a private terminal instance holding no terminal, and (for the verification unit) no network
    interface but loopback."""
    problems = []
    if not isinstance(found, dict) or set(found) != CONFINEMENT_KEYS or not isinstance(found.get('caps'), dict) \
            or set(found['caps']) != set(CAPS) or not isinstance(found.get('pts'), list) \
            or not isinstance(found.get('interfaces'), list):
        raise ValueError('The owner unit did not report its confinement.')
    if not (isinstance(found['invocation'], str) and re.fullmatch(r'[0-9a-f]{32}', found['invocation'])):
        problems.append('no systemd invocation')
    if found['uid'] != owner_uid() or found['euid'] != found['uid']:
        problems.append('not the owner\'s user')
    if found['pid'] != 1:
        problems.append('not alone in a private PID namespace (PID ' + str(found['pid'])[:12] + ')')
    if found['no_new_privs'] != '1':
        problems.append('new privileges allowed')
    held = sorted(k for k, v in found['caps'].items() if v != NO_CAPS)
    if held:
        problems.append('capabilities held: ' + ', '.join(held))
    if set(found['pts']) - {'ptmx'}:
        problems.append('a shared terminal instance')
    if not network and found['interfaces'] != ['lo']:
        problems.append('a network interface besides loopback')
    if problems:
        raise ValueError('The owner unit is not confined as built: ' + '; '.join(problems) + '.')
    return found


def _marked(text, mark):
    """The JSON object on the last line of a unit's answer that starts with `mark`, bounded."""
    text = str(text)
    if len(text) > ANSWER_LIMIT:
        raise ValueError('The owner unit answered more than ' + str(ANSWER_LIMIT) + ' bytes.')
    line = next((x for x in reversed(text.splitlines()) if x.startswith(mark)), None)
    try:
        found = json.loads(line[len(mark):]) if line else None
    except ValueError:
        found = None
    return found if isinstance(found, dict) else None


#: The exact keys an owner-discovered plan may carry. A full --system plan carries Hermes; a selected-tools plan
#: carries it exactly when it names hermes, and nothing else is accepted from the owner's unit.
PLAN_KEYS = {'role', 'scope', 'tools', 'blocked', 'packages', 'arch_transaction'}
FULL_KEYS = PLAN_KEYS | {'hermes'}
ONLY_KEYS = PLAN_KEYS | {'only', 'relocked', 'relinked', 'repair'}


def _plans_hermes(only) -> bool:
    return not only or 'hermes' in only
HERMES_ACTIONS = {'skip', 'blocked', 'current', 'update'}
HEX = re.compile(r'[0-9a-f]{64}\Z')
HEX512 = re.compile(r'[0-9a-f]{128}\Z')
COMMIT = re.compile(r'[0-9a-f]{40}\Z')
SEMVER = re.compile(r'\d+\.\d+\.\d+(?:[-.][0-9A-Za-z.]+)?\Z')


def _expected_tools(only) -> set:
    import ce_machine_update as mu
    if not only:
        return {'npm', 'claude', 'claude_sha256', 'agy', 'agy_url', 'agy_sha512', 'oh_my_zsh'}   # and hermes, when planned
    want = set()
    if only & set(mu.NPM_NAMES):
        want.add('npm')
    if 'claude' in only:
        want |= {'claude', 'claude_sha256'}
    if 'agy' in only:
        want |= {'agy', 'agy_url', 'agy_sha512'}
    if 'oh-my-zsh' in only:
        want.add('oh_my_zsh')
    return want


def _check_hermes(hermes, tools, only=None):
    """A plan's Hermes step, in the shape ce_hermes_update.plan_system answers: a known action, a short reason, a
    valid pin when it names one, and the tools entry exactly when it updates. Named with --only it is current or an
    update, with its pin: anything else blocks the selection before it is approved."""
    import ce_hermes_paths as hp
    if not isinstance(hermes, dict) or hermes.get('action') not in HERMES_ACTIONS \
            or set(hermes) - {'action', 'detail', 'pin'} or not isinstance(hermes.get('detail', ''), str):
        raise ValueError('Tool version discovery returned an unreadable Hermes plan.')
    if 'pin' in hermes:
        hp.validate_pin(hermes['pin'])
    updates = hermes['action'] == 'update'
    if (updates and 'pin' not in hermes) or tools.get('hermes') != (hermes['pin']['tag'] if updates else None):
        raise ValueError('Tool version discovery returned a Hermes step for another release.')
    if only and (hermes['action'] not in ('current', 'update') or 'pin' not in hermes):
        raise ValueError('Tool version discovery returned no Hermes release to update to.')


def checked_tool_inputs(text, only=None, running=None) -> dict:
    """The unit's answer, accepted only in the exact shape a plan for this selection binds: data, never
    instructions. Exact keys and value forms; no Hermes, no packages for a tools-only plan; a lock whose every
    record checks (ce_machine_update.checked_npm_lock); and, given `running` (what root reads each npm launcher
    to run now), every npm tool the selection did not name held at exactly that version. The plan returned is
    rebuilt from the checked values, never the unit's own object."""
    import ce_machine_update as mu
    found = _marked(text, TOOLS_MARK)
    if not isinstance(found, dict) or set(found) != {'resolved', 'npm_locked', 'confinement'} \
            or not isinstance(found['resolved'], dict):
        raise ValueError('Tool version discovery returned no readable inputs.')
    confined = checked_confinement(found['confinement'], network=True)
    resolved = found['resolved']
    tools = resolved.get('tools')
    only = frozenset(only or ())
    if resolved.get('role') != 'dev' or sorted(resolved.get('only') or ()) != sorted(only) \
            or not isinstance(tools, dict) or resolved.get('blocked') or resolved.get('scope') != [mu.SYSTEM]:
        raise ValueError('Tool version discovery answered for another selection.')
    keys = (ONLY_KEYS if only else FULL_KEYS) | ({'hermes'} if _plans_hermes(only) else set())
    optional_tools = ({'hermes'} if _plans_hermes(only) else set()) | (
        {'agy_sha256'} if (not only or 'agy' in only) and 'agy_sha256' in tools else set())
    if set(resolved) - keys or not (PLAN_KEYS | ({'hermes'} if _plans_hermes(only) else set())) <= set(resolved) \
            or set(tools) - optional_tools != _expected_tools(only):
        raise ValueError('Tool version discovery returned inputs a plan for this selection does not carry.')
    if _plans_hermes(only):
        _check_hermes(resolved['hermes'], tools, only)
    relocked, relinked, repair = {}, [], None
    if only:
        if resolved['packages'] != [] or resolved['arch_transaction'] is not None:
            raise ValueError('A tools-only discovery named packages.')
        relocked = resolved.get('relocked', {})
        if not isinstance(relocked, dict) or any(name not in mu.NPM_NAMES or name in only
                                                 or not (isinstance(v, str) and mu.EXACT.fullmatch(v))
                                                 for name, v in relocked.items()):
            raise ValueError('Tool version discovery returned an inexact relock.')
        relinked = resolved.get('relinked', [])
        if not isinstance(relinked, list) or relinked != sorted(set(relinked)) \
                or any(name not in mu.NPM_NAMES or name not in only for name in relinked):
            raise ValueError('Tool version discovery returned an inexact relink.')
        repair = resolved.get('repair')
        if 'repair' in resolved and not (isinstance(repair, str) and 0 < len(repair) <= 200
                                         and repair.isprintable()):
            raise ValueError('Tool version discovery returned an unreadable npm tree repair.')
    elif resolved['arch_transaction'] != 'pacman -Syu --needed' or not isinstance(resolved['packages'], list) \
            or not all(isinstance(p, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9@+_.-]*', p) for p in resolved['packages']):
        raise ValueError('Tool version discovery returned other package inputs.')
    for key, form in (('claude', SEMVER), ('claude_sha256', HEX),
                      ('agy', SEMVER), ('agy_url', mu.AGY_URL_RE), ('agy_sha512', HEX512),
                      ('agy_sha256', HEX), ('oh_my_zsh', COMMIT)):
        if key in tools and not (isinstance(tools[key], str) and form.fullmatch(tools[key])):
            raise ValueError('Tool version discovery returned an inexact ' + key + '.')
    npm = tools.get('npm')
    locked = None
    if npm is not None:
        if not isinstance(npm, dict) or set(npm) != set(mu.NPM) \
                or not all(isinstance(v, str) and mu.EXACT.fullmatch(v) for v in npm.values()):
            raise ValueError('Tool version discovery returned inexact npm versions.')
        if only and running is not None:
            moved = sorted(name for name, package in mu.NPM_NAMES.items()
                           if name not in only and npm[package] != running.get(package))
            if moved or any(v != running.get(mu.NPM_NAMES[name]) for name, v in relocked.items()):
                raise ValueError('Tool version discovery moved npm tools nobody named: '
                                 + ', '.join(moved or sorted(relocked)) + '.')
        locked = found['npm_locked']
        if not isinstance(locked, dict) or set(locked) != {'manifest', 'lock'} \
                or locked['manifest'] != mu.npm_manifest(npm) or not isinstance(locked['lock'], str):
            raise ValueError('Tool version discovery returned a lock for other versions.')
        mu.checked_npm_lock(locked['lock'], npm)
        locked = {'manifest': mu.npm_manifest(npm), 'lock': locked['lock']}
    elif found['npm_locked'] is not None:
        raise ValueError('Tool version discovery returned a lock nobody asked for.')
    # Rebuilt from the checked values alone.
    plan = {'role': 'dev', 'scope': [mu.SYSTEM], 'blocked': {}, 'arch_transaction': resolved['arch_transaction'],
            'packages': list(resolved['packages']),
            'tools': {key: (dict(value) if key == 'npm' else value) for key, value in tools.items()}}
    if only:
        plan.update(only=sorted(only), relocked=dict(relocked))
        if 'relinked' in resolved:
            plan['relinked'] = list(relinked)
        if repair is not None:
            plan['repair'] = repair
    if _plans_hermes(only):
        plan['hermes'] = json.loads(json.dumps(resolved['hermes']))
    return {'resolved': plan, 'npm_locked': locked, 'confinement': confined}


_OOM_RE = re.compile(r'\boom[- ]kill(?:ed)?\b|\bout of memory\b', re.IGNORECASE)
_SIGNAL_RE = re.compile(r'died with <Signals\.(SIG[A-Z0-9]+):\s*\d+>|\bkilled by (SIG[A-Z0-9]+)\b')


def _needs_npm_lock(only) -> bool:
    import ce_machine_update as mu
    return not only or bool(frozenset(only) & set(mu.NPM_NAMES))


def _discovery_phase(text) -> str | None:
    """The last phase marker emitted by the discovery unit before it exited."""
    for line in reversed(str(text or '').splitlines()):
        if line.startswith(TOOLS_PHASE_MARK):
            return line[len(TOOLS_PHASE_MARK):].strip() or None
    return None


def _signal_name(num: int) -> str:
    try:
        return signal.Signals(num).name
    except ValueError:
        return 'signal ' + str(num)


def _unit_name(argv) -> str | None:
    for arg in argv:
        if arg == '--':
            break
        if arg.startswith('--unit='):
            return arg[len('--unit='):]
    return None


def _unit_result(unit: str | None) -> tuple[str | None, int | None]:
    """Read systemd's Result and killing signal for a failed transient unit, then clear its failed state."""
    if not unit:
        return None, None
    try:
        rc, out = c.capture(['systemctl', 'show', '--property=Result', '--property=ExecMainCode',
                             '--property=ExecMainStatus', unit], timeout=10, stdin=subprocess.DEVNULL)
        if rc != 0:
            return None, None
        props = {}
        for line in out.splitlines():
            key, sep, value = line.partition('=')
            if sep:
                props[key.strip()] = value.strip()
        result = props.get('Result') or None
        sig = None
        if props.get('ExecMainCode') in ('2', '3', 'killed', 'dumped') and (props.get('ExecMainStatus') or '').isdigit():
            sig = int(props['ExecMainStatus'])
        return result, sig
    finally:
        c.capture(['systemctl', 'reset-failed', unit], timeout=10, stdin=subprocess.DEVNULL)


def _unit_failure(label, rc, text, *, memory_max=None, context=None, confined=True,
                  unit_result=None, unit_signal=None) -> str:
    """Plain refusal for a failed confined unit: name OOM or a killing signal instead of dumping argv tails."""
    prefix = f'{label} in its confined unit failed: ' if confined else f'{label} failed: '
    where = (' ' + context) if context else ''
    limit = f' ({memory_max})' if memory_max else ''
    raw = str(text or '')
    sig_name = _signal_name(unit_signal) if unit_signal else None
    if sig_name is None:
        if rc < 0:
            sig_name = _signal_name(-rc)
        elif 128 < rc <= 192:
            sig_name = _signal_name(rc - 128)
    oom = unit_result == 'oom-kill' or bool(_OOM_RE.search(raw))
    if sig_name is None:
        match = _SIGNAL_RE.search(raw)
        if match:
            sig_name = match.group(1) or match.group(2)
        elif re.search(r'\bSIGKILL\b', raw):
            sig_name = 'SIGKILL'
    if oom:
        return f'{prefix}ran out of memory{limit}{where}.'
    if unit_result == 'timeout':
        return f'{prefix}timed out{where}.'
    if sig_name == 'SIGKILL':
        if memory_max:
            return f'{prefix}killed by SIGKILL, likely ran out of memory{limit}{where}.'
        return f'{prefix}killed by SIGKILL{where}.'
    if sig_name is not None:
        return f'{prefix}killed by {sig_name}{where}.'
    if unit_result == 'signal':
        return f'{prefix}killed by a signal{where}.'
    return prefix + raw[-300:]


def discover(kit, only=None) -> dict:
    """tool_inputs from wherever the plan is made (SEAL #97 R10). A typed plan is made in the confined broker,
    which has no network and runs no owner code; as root, the installed module runs as the owner in a fixed
    transient unit with the network and a read-only home, and only its checked JSON comes back."""
    import ce_kit
    import ce_machine_update as mu
    if not ce_kit._reader_root():
        return tool_inputs(kit, only)
    argv = discovery_argv(kit, only)
    rc, text = c.capture(argv, timeout=TOOLS_RUNTIME + 30, stdin=subprocess.DEVNULL)
    if rc:
        unit_result, unit_signal = _unit_result(_unit_name(argv))
        npm_lock = _needs_npm_lock(only)
        in_lock_phase = npm_lock and _discovery_phase(text) == TOOLS_LOCK_PHASE
        raise ValueError(_unit_failure('Tool version discovery', rc, text,
                                       memory_max=TOOLS_MEMORY_MAX if npm_lock else OWNER_MEMORY_MAX,
                                       context='while resolving the npm lock' if in_lock_phase
                                       else 'while discovering tool versions',
                                       unit_result=unit_result, unit_signal=unit_signal))
    # What each npm launcher runs now, read by root from files: the unit cannot move a tool nobody named.
    running = mu.running_npm() if only and set(only) & set(mu.NPM_NAMES) else None
    return checked_tool_inputs(text, only, running=running)


#: What an owner unit adds to the owner network read: the rest of a coding worker's process isolation
#: (ce_policy.invariant_props) - its own PID namespace and /proc, no inherited ambient capabilities,
#: protected kernel and cgroup state - and a private terminal.
DISCOVERY_ISOLATION = ('PrivatePIDs=yes', 'AmbientCapabilities=', 'ProtectKernelTunables=yes',
                       'ProtectKernelModules=yes', 'ProtectControlGroups=yes', 'RestrictNamespaces=~cgroup',
                       'UMask=0077')
#: The verification unit needs no network at all: running a tool's --version must not reach anything.
NO_NETWORK = ('PrivateNetwork=yes', 'IPAddressDeny=any')


def _owner_unit_argv(kit, prefix, args, *, network, env, runtime, memory_max=None) -> list:
    """One of CE's owner units: owner_net_argv's read (read-only home, no new privileges, no capabilities,
    hidden /run/user, /run/dbus and ~/.ssh) plus DISCOVERY_ISOLATION and a private terminal; with no
    `network`, no network interface but loopback instead of the owner read's internet route."""
    import uuid
    import ce_kit
    from ce_policy import owner_terminal_props
    unit = prefix + uuid.uuid4().hex[:12] + '.service'
    argv = ce_kit.owner_net_argv(['/usr/bin/python3', '-I', str(pathlib.Path(kit) / 'lib/ce_maintenance_inputs.py'),
                                  *args], env=env, runtime=runtime, as_root=True)
    # Keep failed state long enough for _unit_result to inspect systemd's Result, then reset-failed clears it.
    argv = [a for a in argv if a != '--collect']
    if not network:
        argv = [a for a in argv if not a.startswith(('--property=IPAddressAllow=', '--property=IPAddressDeny='))]
    if memory_max is not None:
        argv = [a for a in argv if not a.startswith('--property=MemoryMax=')]
    isolation = (*DISCOVERY_ISOLATION, *(() if network else NO_NETWORK),
                 *(('MemoryMax=' + memory_max,) if memory_max is not None else ()),
                 *owner_terminal_props(unit))
    extra = ['--unit=' + unit] + ['--property=' + p for p in isolation]
    cut = argv.index('--uid=' + c.OWNER)
    return argv[:cut] + extra + argv[cut:]


def discovery_argv(kit, only=None) -> list:
    """The owner's discovery unit: the network npm and the release lookups need, nothing else."""
    return _owner_unit_argv(kit, 'ce-owner-tools-', ['tools', str(kit), json.dumps(sorted(only) if only else [])],
                            network=True, env=TOOLS_ENV, runtime=TOOLS_RUNTIME,
                            memory_max=TOOLS_MEMORY_MAX if _needs_npm_lock(only) else None)


def verification_argv(kit, tools) -> list:
    """The owner's verification unit: each named tool's launcher, run as an executing observation does, with
    no network."""
    return _owner_unit_argv(kit, 'ce-owner-verify-', ['versions', str(kit), json.dumps(sorted(tools))],
                            network=False, env=(), runtime=VERSIONS_RUNTIME)


OBSERVATION_KEYS = {'state', 'value', 'source', 'reason'}
OBSERVED_VALUE = re.compile(r'[0-9A-Za-z][0-9A-Za-z.+-]{0,63}\Z')


def checked_versions(text, tools) -> dict:
    """{tool: observation} from the verification unit, accepted only for exactly the named tools, each in an
    executing observation's own shape: present means the launcher ran and agreed with its files."""
    found = _marked(text, VERSIONS_MARK)
    if not isinstance(found, dict) or set(found) != {'observed', 'confinement'} or not isinstance(found['observed'], dict):
        raise ValueError('Tool verification returned no readable observations.')
    checked_confinement(found['confinement'], network=False)
    observed = found['observed']
    if set(observed) != set(tools):
        raise ValueError('Tool verification answered for other tools.')
    for tool, o in observed.items():
        if not isinstance(o, dict) or set(o) != OBSERVATION_KEYS or o['state'] not in ('present', 'missing', 'unknown') \
                or not isinstance(o['reason'], str) or len(o['reason']) > 400 \
                or (o['state'] == 'present') != (isinstance(o['value'], str) and bool(OBSERVED_VALUE.fullmatch(o['value']))) \
                or (o['state'] != 'present' and o['value'] is not None) \
                or o['source'] != ('executable' if o['state'] == 'present' else 'metadata'):
            raise ValueError('Tool verification returned an unreadable observation of ' + str(tool)[:40] + '.')
    return observed


def verified_launchers(kit, tools) -> dict:
    """Run the named tools' launchers in the verification unit (from root, where this process may not run
    owner code): the same executing observation the direct path makes, checked. A unit that cannot start
    or answer fails verification; files never stand in for a run."""
    argv = verification_argv(kit, tools)
    rc, text = c.capture(argv, timeout=VERSIONS_RUNTIME + 30, stdin=subprocess.DEVNULL)
    if rc:
        unit_result, unit_signal = _unit_result(_unit_name(argv))
        raise ValueError(_unit_failure('Tool verification', rc, text, memory_max=OWNER_MEMORY_MAX,
                                       unit_result=unit_result, unit_signal=unit_signal))
    return checked_versions(text, tools)


def select(kit, only=None):
    """Resolve exact inputs, with fresh package metadata isolated from pacman's live sync DB."""
    import ce_machine_update as mu
    found = discover(kit, only)
    resolved = found['resolved']
    if found['npm_locked'] is not None:
        resolved['npm_locked'] = found['npm_locked']
    recipes = {str(p.relative_to(kit)): mu.file_sha256(p) for p in sorted((kit / 'vendor').glob('*')) if p.is_file()}
    recipes['templates/toolchain.json'] = mu.file_sha256(kit / 'templates/toolchain.json')
    # A tools-only run installs no package, so its approval is not tied to the package database.
    packages = None if only else fresh_packages(resolved['packages'])
    return {'resolved': resolved, 'packages': packages, 'recipes': recipes}


def fresh_packages(packages):
    """A fixed root-owned metadata reader can reach mirrors; the broker cannot."""
    argv = ['systemd-run', '--quiet', '--collect', '--wait', '--pipe', '--service-type=exec',
            '--expand-environment=no', '--property=User=root', '--property=NoNewPrivileges=yes',
            '--property=ProtectSystem=strict', '--property=ProtectHome=yes', '--property=PrivateTmp=yes',
            '--property=UMask=0077', '--property=CacheDirectory=ce-dev/package-metadata',
            '--property=CacheDirectoryMode=0711',
            '--property=RuntimeMaxSec=240', '--property=Environment=PATH=/usr/bin',
            '--property=Environment=LANG=C.UTF-8', '--', '/usr/bin/python3', '-I',
            str(c.INSTALLED / 'lib/ce_maintenance_inputs.py'), 'snapshot', json.dumps(packages)]
    rc, text = c.capture(argv, timeout=270)
    if rc:
        raise ValueError(_unit_failure('Fresh isolated package metadata inspection', rc, text, confined=False))
    try:
        result = json.loads(text)
        snapshot_path(result['snapshot'])
    except (ValueError, KeyError, TypeError) as error:
        raise ValueError('Fresh package metadata has no verified snapshot receipt.') from error
    return result


def _plans_dir() -> pathlib.Path:
    return SNAPSHOTS / 'plans'


def _require_protected_dir(path: pathlib.Path, label: str, *, mode_mask: int = 0o022) -> None:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != INPUT_OWNER or info.st_mode & mode_mask:
        raise ValueError(label + ' is not a protected root directory.')


def _prune_expired_plans(plans: pathlib.Path, *, now: float, max_age: float, keep: pathlib.Path) -> None:
    try:
        entries = list(plans.iterdir())
    except OSError:
        return
    for entry in entries:
        if entry == keep or entry.suffix != '.json':
            continue
        try:
            info = entry.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != INPUT_OWNER:
                continue
            expired = (now - info.st_mtime) > max_age
            try:
                with entry.open('rb') as f:
                    doc = json.load(f)
                planned_at = doc.get('planned_at') if isinstance(doc, dict) else None
                if isinstance(planned_at, (int, float)) and not isinstance(planned_at, bool) and math.isfinite(planned_at):
                    expired = (now - planned_at) > max_age
            except (OSError, ValueError):
                pass
            if expired:
                entry.unlink(missing_ok=True)
        except OSError:
            continue


def save_plan(plan_digest: str, plan: dict, *, now: float | None = None, max_age: float = PLAN_MAX_AGE) -> pathlib.Path:
    """Persist a planned maintenance payload keyed by its plan_digest in a root-owned directory."""
    import ce_admin_store as st
    match = PLAN_DIGEST_RE.fullmatch(plan_digest) if isinstance(plan_digest, str) else None
    if not match:
        raise ValueError('Maintenance plan digest is malformed.')
    if not isinstance(plan, dict) or st.digest(plan) != plan_digest:
        raise ValueError('Maintenance plan does not match its digest.')
    SNAPSHOTS.mkdir(mode=0o711, parents=True, exist_ok=True)
    plans = _plans_dir()
    plans.mkdir(mode=0o700, exist_ok=True)
    _require_protected_dir(SNAPSHOTS, 'Package snapshot directory')
    _require_protected_dir(plans, 'Maintenance plan directory', mode_mask=0o077)
    planned_at = int(time.time() if now is None else now)
    payload = st.canonical({'plan_digest': plan_digest, 'planned_at': planned_at, 'plan': plan})
    target = plans / (match.group(1) + '.json')
    tmp = plans / f'.{match.group(1)}.{os.getpid()}.{time.time_ns()}.tmp'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    _prune_expired_plans(plans, now=planned_at, max_age=max_age, keep=target)
    return target


def load_plan(plan_digest: str, *, now: float | None = None, max_age: float = PLAN_MAX_AGE) -> dict:
    """Load and authenticate a persisted maintenance plan by plan_digest, enforcing ownership, digest and age."""
    import ce_admin_store as st
    match = PLAN_DIGEST_RE.fullmatch(plan_digest) if isinstance(plan_digest, str) else None
    if not match:
        raise ValueError('Maintenance plan digest is malformed; ask dev.release.plan again.')
    plans = _plans_dir()
    try:
        _require_protected_dir(SNAPSHOTS, 'Package snapshot directory')
        _require_protected_dir(plans, 'Maintenance plan directory', mode_mask=0o077)
    except FileNotFoundError:
        raise ValueError('No saved maintenance plan for ' + plan_digest + '; ask dev.release.plan again.') from None
    target = plans / (match.group(1) + '.json')
    try:
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        raise ValueError('No saved maintenance plan for ' + plan_digest + '; ask dev.release.plan again.') from None
    except OSError:
        raise ValueError('Saved maintenance plan is not a protected root file; ask dev.release.plan again.') from None
    with os.fdopen(fd, 'rb') as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != INPUT_OWNER or info.st_mode & 0o077:
            raise ValueError('Saved maintenance plan is not a protected root file; ask dev.release.plan again.')
        try:
            record = json.load(f)
        except ValueError:
            raise ValueError('Saved maintenance plan is unreadable; ask dev.release.plan again.') from None
    if (not isinstance(record, dict) or set(record) != {'plan_digest', 'planned_at', 'plan'}
            or record['plan_digest'] != plan_digest or not isinstance(record['plan'], dict)
            or isinstance(record['planned_at'], bool)
            or not isinstance(record['planned_at'], (int, float))
            or not math.isfinite(record['planned_at'])):
        raise ValueError('Saved maintenance plan is malformed; ask dev.release.plan again.')
    current = time.time() if now is None else now
    age = current - record['planned_at']
    if age > max_age:
        hours = max_age / 3600
        bound = f'{int(hours)} hours' if hours.is_integer() else f'{int(max_age)}s'
        raise PlanExpiredError(
            f'The saved maintenance plan for {plan_digest} is older than {bound} ({int(max_age)}s); '
            'ask dev.release.plan again.'
        )
    if age < -PLAN_FUTURE_SKEW:
        raise PlanExpiredError(
            f'The saved maintenance plan for {plan_digest} has an invalid timestamp; ask dev.release.plan again.'
        )
    if st.digest(record['plan']) != plan_digest:
        raise ValueError('The saved maintenance plan does not match ' + plan_digest + '; ask dev.release.plan again.')
    return record


def snapshot_path(identity):
    if not isinstance(identity, str) or not re.fullmatch(r'[0-9a-f]{64}', identity):
        raise ValueError('Package snapshot identity is malformed.')
    path = SNAPSHOTS / identity
    for parent in (path, SNAPSHOTS):
        try:
            info = parent.lstat()
        except FileNotFoundError:
            raise ValueError('Package snapshot is missing; plan and approve again.') from None
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != INPUT_OWNER or info.st_mode & 0o022:
            raise ValueError('Package snapshot is not a protected root directory.')
    return path


def acquire(packages):
    """Refresh only a disposable copy; retain exact accepted metadata and local inventory."""
    import ce_machine_update as mu
    import shutil
    import tempfile
    if not isinstance(packages, list) or not packages or any(
            not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9@+_.-]*', name)
            for name in packages):
        raise ValueError('Package metadata inspection requires literal package names.')
    SNAPSHOTS.mkdir(mode=0o711, parents=True, exist_ok=True)
    before = mu.package_state()
    with tempfile.TemporaryDirectory(prefix='.acquire-', dir=SNAPSHOTS) as temporary:
        pathlib.Path(temporary).chmod(0o711)
        db = pathlib.Path(temporary) / 'db'
        db.mkdir(mode=0o755)
        db.chmod(0o755)
        shutil.copytree(LOCAL_DB, db / 'local')
        (db / 'sync').mkdir(mode=0o755)
        (db / 'sync').chmod(0o755)
        command = ['pacman', '-Syup', '--needed', '--noconfirm', '--noprogressbar', '--dbpath', str(db),
                   '--logfile', '/dev/null', '--print-format', '%n\t%v\t%h', *packages]
        rc, text = c.capture(command, timeout=180)
        if rc:
            raise ValueError('Isolated package metadata refresh failed: ' + text[-300:])
        after = mu.package_state()
        if before != after:
            raise ValueError('Live package inputs changed during isolated inspection; inspect again.')
        selected = mu.package_inputs(packages, dbpath=db)
        if {key: selected[key] for key in before} != after:
            raise ValueError('Package configuration/installed inventory changed during inspection.')
        for member in (db / 'sync').iterdir():
            fd = os.open(member, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise ValueError('Package snapshot sync member is not a regular file.')
                os.fchown(fd, INPUT_OWNER, -1)
                os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
        db.chmod(0o700)
        identity = hashlib.sha256(json.dumps(selected, sort_keys=True).encode()).hexdigest()
        target = SNAPSHOTS / identity
        if target.exists():
            if mu.package_inputs(packages, dbpath=snapshot_path(identity)) != selected:
                raise ValueError('Retained package snapshot differs from its content identity.')
        else:
            os.rename(db, target)
        return dict(selected, snapshot=identity)


def load(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(fd, 'rb') as f:
        info = os.fstat(f.fileno())
        if info.st_uid != INPUT_OWNER or info.st_mode & 0o022 or not stat.S_ISREG(info.st_mode):
            raise ValueError('Approved maintenance input is not a protected root file.')
        selected = json.load(f)
    if set(selected) != {'resolved', 'packages', 'recipes'}:
        raise ValueError('Incomplete approved maintenance input.')
    return selected


def verify(selected, kit):
    import ce_machine_update as mu
    for rel, digest in selected['recipes'].items():
        if pathlib.Path(rel).is_absolute() or '..' in pathlib.Path(rel).parts or mu.file_sha256(kit / rel) != digest:
            raise ValueError('A selected installation recipe changed; plan and approve again.')
    if selected['resolved'].get('only'):
        if selected['packages'] is not None or selected['resolved']['packages']:
            raise ValueError('A tools-only approval names packages; plan and approve again.')
    else:
        packages = selected['packages']
        snapshot = packages.get('snapshot')
        actual = mu.package_inputs(selected['resolved']['packages'], dbpath=snapshot_path(snapshot)) if snapshot \
            else mu.package_inputs(selected['resolved']['packages'])
        expected = {key: value for key, value in packages.items() if key != 'snapshot'}
        if actual != expected:
            raise ValueError('The selected package database or transaction changed; plan and approve again.')


def hook(path, kit):
    """Pacman calls this while holding its native database lock, before any mutation."""
    import ce_machine_update as mu
    verify(load(path), pathlib.Path(kit))
    mu.governed_boundary()


def prepare_hook(kit, resolved):
    path = os.environ.get(INPUT_ENV)
    selected = load(path)
    if resolved != selected['resolved']:
        raise ValueError('Selected tool or dependency inputs changed; plan and approve again.')
    verify(selected, kit)
    hooks = pathlib.Path(path).parent / 'pacman-hooks'
    hooks.mkdir(mode=0o700, exist_ok=False)
    code = ('import sys; sys.path.insert(0, ' + repr(str(c.INSTALLED / 'lib'))
            + '); import ce_maintenance_inputs as m; m.hook(sys.argv[1], sys.argv[2])')
    command = ['/usr/bin/python3', '-I', '-c', code, str(path), str(kit)]
    text = ('[Trigger]\nOperation=Install\nOperation=Upgrade\nOperation=Remove\nType=Package\nTarget=*\n'
            '[Action]\nDescription=Verify approved OS package inputs\nWhen=PreTransaction\nAbortOnFail\n'
            'Exec=' + ' '.join(shlex.quote(a) for a in command) + '\n')
    (hooks / '00-ce-approved-inputs.hook').write_text(text)
    return hooks


def transact(path, kit, hooks):
    """Inside a private mount namespace: fresh sync metadata, real installed DB and native lock."""
    import ce_machine_update as mu
    if os.readlink('/proc/self/ns/mnt') == os.readlink('/proc/1/ns/mnt'):
        raise ValueError('Fresh metadata transactions require a private mount namespace.')
    # prepare_hook already verified the inputs. Pacman's AbortOnFail hook rechecks them under its lock.
    selected = load(path)
    source = snapshot_path(selected['packages']['snapshot']) / 'sync'
    info = source.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != INPUT_OWNER or info.st_mode & 0o022:
        raise ValueError('Package snapshot sync directory is unsafe.')
    for entry in source.iterdir():
        info = entry.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != INPUT_OWNER or info.st_mode & 0o022:
            raise ValueError('Package snapshot sync member is unsafe.')
    subprocess.run(['mount', '--bind', str(source), str(SYNC_DB)], check=True)
    subprocess.run(['mount', '-o', 'remount,bind,ro', str(SYNC_DB)], check=True)
    mu.governed_boundary()
    os.execv('/usr/bin/pacman', mu.pacman_transaction(selected['resolved'], hooks))


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) == 3 and argv[0] == 'tools':
        # The owner's discovery unit (discover): never root, so it can run the owner's npm and nothing more.
        if os.geteuid() == 0:
            raise ValueError('Tool version discovery runs as the owner, never as root.')
        c.require_host(c.HOSTS['dev'], root=False)
        only = json.loads(argv[2])
        found = tool_inputs(
            pathlib.Path(argv[1]),
            frozenset(only) if only else None,
            on_phase=lambda phase: print(TOOLS_PHASE_MARK + phase, flush=True),
        )
        print(TOOLS_MARK + json.dumps(dict(found, confinement=confinement()), sort_keys=True))
        return 0
    if len(argv) == 3 and argv[0] == 'versions':
        # The owner's verification unit (verified_launchers): run each named launcher, as the owner only.
        if os.geteuid() == 0:
            raise ValueError('Tool verification runs as the owner, never as root.')
        c.require_host(c.HOSTS['dev'], root=False)
        import ce_toolchain
        tools = json.loads(argv[2])
        if not isinstance(tools, list) or not tools or set(tools) - set(ce_toolchain.EXECUTED):
            raise ValueError('Tool verification runs only the owner-installed launchers.')
        observed = {tool: ce_toolchain.observe(tool, execute=True, confined=True) for tool in tools}
        observed = {tool: dict({k: o.get(k) for k in OBSERVATION_KEYS}, reason=str(o.get('reason') or '')[:400])
                    for tool, o in observed.items()}
        print(VERSIONS_MARK + json.dumps({'observed': observed, 'confinement': confinement()}, sort_keys=True))
        return 0
    c.require_host(c.HOSTS['dev'], root=True)
    if len(argv) == 2 and argv[0] == 'snapshot':
        print(json.dumps(acquire(json.loads(argv[1])), sort_keys=True))
        return 0
    if len(argv) == 4 and argv[0] == 'transact':
        transact(*argv[1:])
        return 0
    raise ValueError('usage: ce_maintenance_inputs.py snapshot PACKAGES_JSON | transact INPUT KIT HOOKS | tools KIT ONLY_JSON'
                     ' | versions KIT TOOLS_JSON')


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print('Package metadata/transaction refused: ' + str(error), file=sys.stderr)
        sys.exit(1)
