"""Independent confined-worker policy and trusted-owner Orca validation."""
from __future__ import annotations
from pathlib import Path
from ce_owner_pts import properties as owner_terminal_props

INVARIANT_FILE='10-ce-security.conf'
RUNTIME_FILE='20-ce-runtime.conf'
PROJECT_FILE='50-ce-projects.conf'
# Removed only by Orca policy staging, never by a registry mutation.
RETIRED_ORCA_DROPINS=(INVARIANT_FILE,RUNTIME_FILE,PROJECT_FILE)
# Linux capabilities on the fixed Arch LTS machines. Accept future additions, but
# never mistake a nonempty, restricted set for the owner's ordinary sudo authority.
OWNER_CAPABILITIES=frozenset(('chown dac_override dac_read_search fowner fsetid kill setgid setuid '
    'setpcap linux_immutable net_bind_service net_broadcast net_admin net_raw ipc_lock ipc_owner '
    'sys_module sys_rawio sys_chroot sys_ptrace sys_pacct sys_admin sys_boot sys_nice sys_resource '
    'sys_time sys_tty_config mknod lease audit_write audit_control setfcap mac_override mac_admin '
    'syslog wake_alarm block_suspend audit_read perfmon bpf checkpoint_restore').split())


def _default_home() -> Path:
    import ce_core
    return ce_core.HOME


def _default_owner() -> str:
    import ce_core
    return ce_core.OWNER


def invariant_props(home=None):
    if home is None:
        home = _default_home()
    return [
        'NoNewPrivileges=yes', 'ProtectSystem=strict', 'ProtectHome=read-only',
        'PrivatePIDs=yes', 'PrivateDevices=yes',
        # PID1 may itself inherit capabilities (notably under nspawn). A uid change
        # and PrivateDevices' two-capability exclusion do not clear CapInh.
        'CapabilityBoundingSet=', 'AmbientCapabilities=',
        'PrivateTmp=yes', 'RestrictSUIDSGID=yes', 'ProtectKernelTunables=yes',
        'ProtectKernelModules=yes', 'ProtectControlGroups=yes',
        'RestrictNamespaces=~cgroup',
        f'InaccessiblePaths=-{home}/.ssh -/run/user -/run/dbus -/root',
        'UMask=0077',
    ] + owner_terminal_props()


def admin_props():
    """Transient unit properties for CE ADMIN AGENT.

    This mode is intentionally NOT confined: it exists so the owner can hand an
    agent their own authority. The sandbox invariants are absent on purpose —
    NoNewPrivileges would block sudo outright, and ProtectSystem/ProtectHome/
    RestrictSUIDSGID/InaccessiblePaths would defeat the administration it is for.
    Only lifecycle control and the shared resource budget are retained; the slice
    keeps admin work inside the same accounted memory/task guardrail as workers.
    Never add this property set to a coding-worker path.
    """
    return ['NoNewPrivileges=no', 'KillMode=control-group', 'TimeoutStopSec=30', 'UMask=0022']


def agent_paths(cfg, home, project=None):
    repos=[project] if project else cfg['repos']
    paths=[str(home/p/r) for r in repos for p in ('dev','worktrees')]
    # Root-only config is validated on loading. No authority to write launchers/SSH.
    for p in cfg['writable_profiles']:
        # Cleanup's run records and keeps are what CE settles and resumes from: never an agent's to write.
        if p in ('.ssh','.local','.local/bin','.local/state','.local/state/ce-dev','.local/state/ce-dev/orca-bin','.local/state/ce-dev/cleanup','dev','worktrees','.config','.') or p.startswith('.ssh/') or p.startswith('.local/bin/') or p.startswith('.local/state/ce-dev/orca-bin/') or p.startswith('.local/state/ce-dev/cleanup/'):
            raise ValueError('Forbidden writable profile '+p)
        paths.append(str(home/p))
    return sorted(set(paths))


def confined_can_write(path, cfg, home=None):
    """The explicit worker's write set, independent of trusted Orca and owner sudo."""
    if home is None:
        home = _default_home()
    target=Path(path).resolve() if Path(path).is_absolute() else (home/path).resolve()
    for allowed in agent_paths(cfg,home):
        a=Path(allowed)
        if target==a or a in target.parents:return True
    return False


def orca_workspace_root_ok(root, cfg, home=None):
    """An approved worktree base, not a claim about trusted Orca's OS authority.

    ~/worktrees itself is root-owned; its registered repository folders are usable.
    Owner sudo can write elsewhere, but does not change the workspace convention.
    """
    if home is None:
        home = _default_home()
    base=Path(root) if Path(root).is_absolute() else home/root
    return base==home/'worktrees' or any(base==home/'worktrees'/r or
        (home/'worktrees'/r) in base.parents for r in cfg.get('repos',()))


def orca_dropins(cfg, home=None):
    # The base unit owns identity, firewall admission, lifecycle and accounting.
    # Never compose it from invariant_props(): those belong to confined workers.
    return {}


def memory_budget(visible_gib):
    # Leave several GiB for OS/admin; the 64-GiB profile has ~62.8 GiB visible.
    # Its 60-GiB hard ceiling leaves ~2.8 GiB visible outside the workload slice.
    # Physical guest visible RAM is slightly below the configured VM number.
    if visible_gib < 8: raise ValueError('Development VM needs at least 8 GiB visible RAM.')
    hard=int(visible_gib)-4
    high=hard-4
    if 60<=visible_gib<=66: high,hard=56,60
    elif 75<=visible_gib<=81: high,hard=70,74
    return high,hard


def slice_text(visible_gib):
    high,hard=memory_budget(visible_gib)
    return ('[Unit]\nDescription=Shared OS development workload budget\n'
            '[Slice]\nMemoryAccounting=yes\nTasksAccounting=yes\nCPUWeight=100\n'
            f'MemoryHigh={high}G\nMemoryMax={hard}G\nTasksMax=32768\n')


def parse_sshd(text):
    """Keywords insensitive; values (e.g. usernames) retain their case."""
    values={}
    for line in text.splitlines():
        parts=line.strip().split(None,1)
        if len(parts)==2: values.setdefault(parts[0].lower(),[]).append(parts[1].strip())
    return values


def sshd_violations(text, owner=None):
    import ce_settings
    if owner is None:
        owner = _default_owner()
    err = ce_settings._check_value(ce_settings._BY_SECTION['']['linux_user'], owner)
    if err:
        return [err]
    values=parse_sshd(text)
    expected={'permitrootlogin':'no','pubkeyauthentication':'yes',
              'passwordauthentication':'no','kbdinteractiveauthentication':'no',
              'allowagentforwarding':'no','authenticationmethods':'publickey'}
    errors=[]
    for k,v in expected.items():
        if values.get(k)!=[v]: errors.append(k+' must equal '+v)
    users=[u for v in values.get('allowusers',[]) for u in v.split()]
    if users!=[owner]: errors.append('AllowUsers must contain exactly '+owner)
    return errors


def unit_properties(text):
    return dict(line.split('=',1) for line in text.splitlines() if '=' in line)


def isolation_violations(props, home=None):
    if home is None:
        home = _default_home()
    expected={'NoNewPrivileges':'yes','ProtectSystem':'strict','ProtectHome':'read-only',
              'PrivateTmp':'yes','PrivatePIDs':'yes','PrivateDevices':'yes','ProtectControlGroups':'yes','RestrictSUIDSGID':'yes'}
    errors=[k+'='+str(props.get(k,'MISSING')) for k,v in expected.items() if props.get(k)!=v]
    hidden=props.get('InaccessiblePaths','')
    for p in (f'{home}/.ssh','/run/user','/run/dbus','/root'):
        if p not in hidden: errors.append('not hidden: '+p)
    return errors


def orca_runtime_violations(props, home=None, owner=None):
    if owner is None:
        owner = _default_owner()
    expected={'User':owner,'Group':owner,'Slice':'ce-workloads.slice',
              'NoNewPrivileges':'no','RestrictSUIDSGID':'no',
              'ProtectProc':'default','ProcSubset':'all',
              'Restart':'on-failure','KillMode':'process','TimeoutStopUSec':'1min'}
    errors=[k+'='+str(props.get(k,'MISSING')) for k,v in expected.items() if props.get(k)!=v]
    for key in ('ProtectSystem','ProtectHome','PrivateTmp','PrivatePIDs','PrivateDevices',
                'ProtectKernelTunables','ProtectKernelModules','ProtectControlGroups',
                'ProtectHostname','ProtectClock','ProtectKernelLogs','PrivateUsers',
                'PrivateNetwork','PrivateIPC','PrivateMounts'):
        if props.get(key)!='no':errors.append(key+'='+str(props.get(key,'MISSING')))
    for key in ('InaccessiblePaths','ReadWritePaths','ReadOnlyPaths','BindPaths','BindReadOnlyPaths',
                'RootDirectory','RootImage'):
        if props.get(key):errors.append(key+' must be empty')
    # systemctl show emits capability names, including for its unrestricted default.
    caps={value.removeprefix('cap_') for value in props.get('CapabilityBoundingSet','').split()}
    if not OWNER_CAPABILITIES<=caps:
        errors.append('CapabilityBoundingSet must not deny owner sudo')
    # systemctl show prints "no" for all namespace flags allowed, "yes" for none.
    if props.get('RestrictNamespaces')!='no':errors.append('RestrictNamespaces must be unrestricted')
    if '/usr/local/lib/ce-dev/bin/ce-firewall-check dev' not in props.get('ExecStartPre',''):
        errors.append('Orca firewall admission is missing')
    return errors
