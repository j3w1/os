"""Orca lifecycle and policy reconciliation. Never restarts active jobs implicitly.

omctl projects orca-default PATH   compares Orca's own default worktree folder
(settings.workspaceDir) with PATH. It never changes it: Orca accepts that only from its Settings.
"""
import argparse,contextlib,ipaddress,json,os,pathlib,stat,subprocess,sys,time
from ce_core import (DEV_HOST, HOME,ORCA_DROPINS,ORCA_ROOT,ORCA_UNIT,ROLLBACK,VAR,atomic,boot_id,capture,config,
                     inspectable,iso_now,local_time,require_host,run,uidgid,user_dir,take_apply,lock)
from ce_dev.style import echo
from ce_policy import RETIRED_ORCA_DROPINS,orca_dropins,orca_runtime_violations,orca_workspace_root_ok,unit_properties
from ce_manage import confirm
from ce_orca_update import management, lifecycle_guard, owner_admin
UNIT=pathlib.Path('/etc/systemd/system')/ORCA_UNIT
DROP=ORCA_DROPINS
# World-readable so the doctor and the console can report pending state unprivileged.
PENDING=VAR/'orca-pending.json'


SCOPE=('Orca runs as j3w1 with trusted-owner authority and sudo; agents run remains explicitly confined. '
       'Orca callers retain agent Password Manager Default-confirmation policy; root can bypass local policy.')

# Orca keeps settings.workspaceDir in profile-state.db and gives OS no supported writer: the CLI has no
# settings verb, and the `settings.update` RPC refuses this key from the local CLI and from agents
# ("Change the workspace folder from Orca Settings"). See docs/agents/ORCA.md.
UNSETTABLE=('There is no supported way for OS to change Orca\'s own default worktree folder. On a paired device open '
            'Orca Settings, choose this server under Host at the top (not under "Apply to"), then set '
            'Orca Settings > General > Workspace folder > "Workspace directory" to the approved folder. '
            'See docs/agents/ORCA.md. Do not hand-edit Orca\'s files.')


_native_run = run
_native_atomic = atomic


def run(argv, *args, **kwargs):
    import ce_orca_window
    ce_orca_window.lifecycle_check(mutating=True)
    grant=ce_orca_window.lifecycle()
    if grant is not None and grant.crossed and argv and argv[0]=='systemctl':
        if len(argv)>1 and argv[1] in ('start','stop','restart','enable','disable') and argv[2:]!=['orca-serve.service']:
            raise ValueError('lifecycle_target_changed')
    return _native_run(argv,*args,**kwargs)


def atomic(path, *args, **kwargs):
    import ce_orca_window
    ce_orca_window.lifecycle_check(mutating=True)
    return _native_atomic(path,*args,**kwargs)

def _valid_pending_marker(value):
    return (isinstance(value,dict) and value.get('state')!='unknown'
            and isinstance(value.get('generation'),str) and bool(value['generation'])
            and all(value.get(key) is None or isinstance(value[key],str) for key in ('staged_at','boot_id'))
            and (value.get('schema_version') is None or type(value['schema_version']) is int))


def pending():
    """The staged-activation marker; None only when it does not exist. Unreadable or malformed is Unknown."""
    import ce_orca_window
    why=None
    try:value=json.loads(PENDING.read_text())
    except FileNotFoundError:return None
    except (OSError,*ce_orca_window.UNREADABLE) as error:why=type(error).__name__
    else:
        if _valid_pending_marker(value):
            return value
        why='not a staged marker (needs a generation)'
    raise ce_orca_window.Unknown('OS cannot read the pending Orca activation marker ('+why+'); '
                                 'check with sudo omctl host orca status --json.')


def pending_view():
    """For reports: the marker, None, or an explicit unknown; never a crash and never 'nothing staged'."""
    import ce_orca_window
    try:return pending()
    except ce_orca_window.Unknown as error:return {'state':'unknown','detail':str(error)}


def generation(texts):
    import hashlib
    return hashlib.sha256('\0'.join(texts).encode()).hexdigest()[:16]


# What the running invocation was started with. orca-pending.json says a newer
# generation was staged; this says which one is live, which the marker alone cannot.
GENERATION=VAR/'orca-generation.json'


def _unit_template():
    return (pathlib.Path(__file__).resolve().parents[1]/'templates/orca-serve.service').read_text()


def expected_generation(cfg=None):
    """The generation this tree would write for `cfg` (default: the installed config)."""
    wanted=orca_dropins(config() if cfg is None else cfg,HOME)
    return generation([_unit_template()]+[wanted[n] for n in sorted(wanted)])


def disk_generation():
    """The generation of the unit and drop-ins as they are on disk, or None if incomplete."""
    try:
        names=sorted(orca_dropins(config(),HOME))
        # Retired files are still effective policy until staging removes them.
        names += [n for n in RETIRED_ORCA_DROPINS if (DROP/n).exists() or (DROP/n).is_symlink()]
        texts=[UNIT.read_text()]+[(DROP/n).read_text() for n in names]
    except (OSError,ValueError,KeyError):return None
    return generation(texts)


def _service_facts():
    rc,out=capture(['systemctl','show','orca-serve.service','-p','InvocationID','-p','ActiveState',
                    '-p','MainPID','-p','ActiveEnterTimestampMonotonic','-p','KillMode'])
    if rc!=0 or not out or not inspectable(rc,out):return None
    return unit_properties(out)


def _policy_mtime_monotonic():
    """Newest write to the unit or a drop-in, on systemd's monotonic clock (seconds)."""
    try:
        paths=[UNIT]+[DROP/n for n in (*orca_dropins(config(),HOME),*RETIRED_ORCA_DROPINS) if (DROP/n).exists()]
        newest=max(p.stat().st_mtime for p in paths)
    except (OSError,ValueError,KeyError):return None
    return newest-(time.time()-time.clock_gettime(time.CLOCK_MONOTONIC))


def running_generation(facts=None):
    """{generation, basis, invocation_id, active}: which policy the live process runs under.

    The record written at activation is authoritative for its own invocation. Without
    one (a start CE did not perform, or a reboot), a service that entered its active
    state after the newest policy write can only be running what is on disk. Anything
    else is honestly unknown."""
    facts=_service_facts() if facts is None else facts
    if facts is None:return {'generation':None,'basis':None,'invocation_id':None,'active':None}
    active=facts.get('ActiveState')=='active';inv=facts.get('InvocationID') or None
    out={'generation':None,'basis':None,'invocation_id':inv,'active':active}
    if not active:return out
    try:rec=json.loads(GENERATION.read_text())
    except (OSError,ValueError):rec=None
    recorded_inv=None
    if isinstance(rec,dict) and inv and isinstance(rec.get('generation'),str) and rec['generation']:
        recorded_inv=rec.get('invocation_id')
        if recorded_inv==inv:
            out.update(generation=rec['generation'],basis='record');return out
    started=facts.get('ActiveEnterTimestampMonotonic','')
    written=_policy_mtime_monotonic()
    if started.isdigit() and written is not None and int(started)/1e6>written:
        disk=disk_generation()
        if disk:out.update(generation=disk,basis='start-time')
    if not out['generation'] and isinstance(recorded_inv,str) and recorded_inv:
        out['recorded_invocation_id']=recorded_inv
    return out


def policy_state(cfg=None):
    """One verdict on generated Orca policy versus what runs.

    DRIFT: disk differs from what this tree generates. PENDING_ACTIVATION: disk is
    current but the live invocation predates it. CURRENT: both agree. STOPPED and
    UNCONFIGURED say the service or the files are absent; NOT_TESTED means the running
    generation cannot be determined from here."""
    expected=expected_generation(cfg);disk=disk_generation();running=running_generation()
    marker=pending_view()
    if disk is None:state='UNCONFIGURED'
    elif disk!=expected:state='DRIFT'
    elif running['active'] is False:state='STOPPED'
    elif running['active'] is None or running['generation'] is None:state='NOT_TESTED'
    elif running['generation']!=disk:state='PENDING_ACTIVATION'
    else:state='CURRENT'
    return {'expected':expected,'disk':disk,'running':running,'active':running['active'],
            'pending_marker':marker,'state':state}


def running_kill_mode(facts=None):
    """Effective KillMode the currently running Orca invocation started under, or None if not active.

    Between installing KillMode=process and the next Orca restart, returns 'mixed' (the old setting)
    so no caller claims agents survive until an invocation actually started with KillMode=process."""
    facts=_service_facts() if facts is None else facts
    if not facts or facts.get('ActiveState')!='active':return None
    inv=facts.get('InvocationID') or None
    try:rec=json.loads(GENERATION.read_text())
    except (OSError,ValueError):rec=None
    if isinstance(rec,dict) and inv and rec.get('invocation_id')==inv:
        km=rec.get('kill_mode')
        return km if km in ('process','mixed') else 'mixed'
    if facts.get('KillMode')!='process':return 'mixed'
    try:state=policy_state().get('state')
    except (OSError,ValueError,KeyError):state=None
    if state=='CURRENT':return 'process'
    return 'mixed'


def record_generation(action):
    """Bind the generation on disk to the invocation that just loaded it.

    Called after the service is up. A failure to write the record must not turn a
    real activation into a reported failure; without it the running generation is
    NOT_TESTED until the next CE-performed start, which is the honest fallback."""
    facts=_service_facts() or {}
    payload={'schema_version':1,'generation':disk_generation(),
             'invocation_id':facts.get('InvocationID'),
             'boot_id':boot_id(),
             'activated_at':iso_now().isoformat(),'action':action}
    if facts.get('KillMode') in ('process','mixed'):payload['kill_mode']=facts['KillMode']
    try:
        atomic(GENERATION,json.dumps(payload,indent=2)+'\n',0o644)
    except OSError as e:
        echo('Could not record the active Orca policy generation ('+type(e).__name__+'); the running generation reads NOT_TESTED until the next OS start.')


def status(check_running=True, allow_pending=True):
    names=['User','Group','Slice','Restart','KillMode','TimeoutStopUSec','ExecStart','ExecStartPre','DropInPaths',
           'MemoryAccounting','TasksAccounting',
           'CapabilityBoundingSet','RestrictNamespaces','ReadWritePaths','ReadOnlyPaths','BindReadOnlyPaths',
           'ProtectProc','ProcSubset',
           'ProtectHostname','ProtectClock','ProtectKernelLogs','PrivateUsers','PrivateNetwork','PrivateIPC','PrivateMounts',
           'RootDirectory','RootImage','ProtectKernelTunables','ProtectKernelModules','LoadState','ActiveState','InvocationID','MainPID','ControlGroup','NoNewPrivileges','ProtectSystem','ProtectHome','PrivateTmp','PrivatePIDs','PrivateDevices','ProtectControlGroups','RestrictSUIDSGID','InaccessiblePaths','BindPaths']
    rc,out=capture(['systemctl','show','orca-serve.service']+['-p'+x for x in names])
    if rc!=0 or not out:
        # A failed read proves nothing about the service; never grade policy from an empty mapping.
        return {'service':{},'errors':[],'context':None,'inspected':False,'pending_activation':pending_view(),
                'detail':'systemctl show failed ('+str(rc)+'): '+((out.splitlines() or ['no output'])[0]),'scope':SCOPE}
    props=unit_properties(out);errors=orca_runtime_violations(props);limitations=[]
    pid=props.get('MainPID','0')
    init=init_problem=None
    if pid.isdigit() and int(pid)>0:
        from ce_context import inspect
        import ce_orca_update
        try:
            # Orca's own server process, under the namespace init when there is one (4.3.32, R4332-10).
            server=ce_orca_update.server_pid(int(pid))
            init=None if server==int(pid) else ce_orca_update._exe_name(int(pid))
        except (ValueError,OSError) as error:
            # Unknown, never "none": a confined observer cannot read Orca's processes, and in a startup window
            # the init has no Orca child yet (4.3.33, R4333-01).
            server,init,init_problem=int(pid),'unknown',str(error)[:160]
        ctx=inspect(server)
        if 'error' in ctx:
            # A confined observer (OM Hermes's) has its own PID namespace and cannot see Orca's process.
            # The unit's NoNewPrivileges= is checked above; only the running process is unchecked here.
            limitations.append('NOT_TESTED: Orca\'s running process could not be inspected from this context ('
                               +ctx['error'][:120]+'); sudo omctl host orca status checks its NNP.')
        elif check_running:
            if ctx.get('no_new_privileges')!=0:
                marker=pending_view()
                if allow_pending and marker and marker.get('state')!='unknown':limitations.append('ACTIVATION PENDING: the running Orca process is still confined (NNP=1).')
                else:errors.append('Running Orca process is still confined; trusted-owner execution requires NNP=0.')
            if ctx.get('euid')!=uidgid()[0]:errors.append('Running Orca process is not j3w1.')
    else:ctx=None
    return {'service':props,'errors':errors,'limitations':limitations,'context':ctx,'inspected':True,'detail':'',
            'namespace_init':init,'namespace_problem':init_problem,
            'pending_activation':pending_view(),'workspace_roots':workspace_roots(),'scope':SCOPE}


def maintenance_hold():
    """CE's own Orca maintenance hold (dev.orca.maintain): which operation paused which automations, until
    when. The administrator's records are root-only, so an owner shell reads it as not inspectable."""
    try:
        import ce_admin_store, ce_orca_maintenance
        held=ce_orca_maintenance.holds(ce_admin_store.Store()) if os.geteuid()==0 else None
    except ce_orca_maintenance.HoldsUnknown as e:
        return {'held':None, 'holds_state':'unknown', 'unreadable_count':e.count,
                'count_exact':e.exact, 'line':str(e)}
    except Exception as e:
        return {'held':None,'line':'OS MAINTENANCE: not readable ('+type(e).__name__+')'}
    if held is None:
        return {'held':None,'line':'OS maintenance: needs sudo to read (sudo omctl host orca status)'}
    if not held:
        return {'held':[],'holds_state':'empty','unreadable_count':0,
                'line':'OS maintenance: none; Orca\'s scheduled automations run as you set them'}
    parts=[h['op']+' paused '+str(len(h['paused']))+' automation(s)'+(' until '+local_time(h['until']) if h.get('until') else '')
           for h in held]
    return {'held':held,'line':'OS MAINTENANCE: Orca\'s scheduled automations are paused: '+'; '.join(parts)
            +'. Ask the Director to "resume Orca automations" with fresh approval; the monitor never resumes these holds.'}


def default_root_reachable(data):
    """True when Orca could still resolve some worktree onto a configured default root.

    createManagedWorktree resolves a git repo's destination as
    `repo.worktreeBasePath ?? settings.workspaceDir` (out/main/index.js: WOe/GOe), so an
    explicit per-repo base path shadows the client default completely. A folder-backed
    repo never places a checkout at all: its create path records the default as
    `orcaCreationWorkspaceLayout` metadata and checks nothing out (out/main/index.js:
    CEa). So the default is live only for a registered git repo carrying no base path.
    Unknown `kind` counts as git: absence of evidence must not read as proof that the
    default is inert. A registry with no git repo at all reaches nothing today, and
    `orca repo add` sets no base path, so registering one is what makes it live again —
    which is the moment the warning becomes something a person can act on.
    """
    git=[r or {} for r in (data.get('repos') or []) if (r or {}).get('kind')!='folder']
    return any(not str(r.get('worktreeBasePath') or '').strip() for r in git)


def workspace_roots():
    """Workspace roots this host can actually observe, and whether Orca could use them.

    Orca resolves a workspace root as `hostSettingOverrides[hostId].defaultWorktreeLocation
    ?? workspaceDir` (resources/.../shared/host-setting-overrides.js: getEffectiveHostSetting).
    The override is written by the settings UI when "Apply to" names a host rather than
    "Client default", and it is stored in the *client's* profile. For a remote host like
    this one, that client is an owner workstation, so the authoritative value for worktrees created over
    the wire is NOT readable here. What this returns is only what the server can see:
    its own local profile, plus any host overrides that profile happens to carry.

    `reachable` is the missing third fact. A default root that no registered repo can
    fall back to cannot strand anything however unwritable it is, and grading it as a
    warning trains people to ignore the row that would matter. It is a property of the
    profile's repo registry, not of the path, so every root from one profile shares it.
    """
    out=[]
    try:cfg=config()
    except (OSError,ValueError,KeyError):return out
    from ce_orca_status_prune import workspace_settings
    for f in sorted((HOME/'.config/orca/profiles').glob('*/profile-state.db')):
        try:data=workspace_settings(f)
        except (OSError,ValueError,subprocess.SubprocessError):continue
        settings=data['settings'];reachable=default_root_reachable(data)
        roots={}
        for host,over in (settings.get('hostSettingOverrides') or {}).items():
            value=(over or {}).get('defaultWorktreeLocation')
            if value and str(value).strip():roots[str(value).strip()]='host override for '+host
        base=settings.get('workspaceDir')
        if base and str(base).strip():roots.setdefault(str(base).strip(),'client default')
        for path,source in roots.items():
            try:ok=orca_workspace_root_ok(path,cfg,HOME)
            except (OSError,ValueError,KeyError):continue
            p=pathlib.Path(path)
            try:stranded=p.is_dir() and any(p.iterdir())
            except OSError:stranded=False
            out.append({'profile':f.parent.name,'path':path,'source':source,
                        'usable':ok,'in_use':stranded,'reachable':reachable})
    return out


PROFILES=HOME/'.config/orca/profiles'
PROFILE_INDEX=HOME/'.config/orca/orca-profile-index.json'


def profile_path(profile=None):
    """The one profile OS reads as Orca's own, chosen deterministically.

    A directory listing is not a choice. Orca names the active profile in
    orca-profile-index.json, and where that name and the listing disagree — or where
    two profiles exist and nothing names one — this refuses instead of picking:
    the wrong profile's settings would be reported as Orca's, silently.
    Pass an explicit profile id to resolve the ambiguity yourself.
    """
    if PROFILES.is_symlink():raise ValueError('Refusing: '+str(PROFILES)+' is a symlink.')
    found=_profiles()
    if not found:raise ValueError('No Orca profile state under '+str(PROFILES)+'; start Orca once first.')
    if profile:
        if profile not in found:
            raise ValueError('No profile '+profile+'; found: '+', '.join(sorted(found)))
        return found[profile]
    active=_active_profile()
    if active and active in found:return found[active]
    if active:
        raise ValueError('Refusing: the profile index names '+active+', which has no orca-data.json or profile-state.db. '
                         'Found: '+', '.join(sorted(found))+'. Name one explicitly with --profile.')
    if len(found)==1:return next(iter(found.values()))
    raise ValueError('Refusing: '+str(len(found))+' profiles and no active one named ('
                     +', '.join(sorted(found))+'). Name one explicitly with --profile.')


def _refuse_unread(what,error):
    import ce_orca_window
    raise ce_orca_window.Unknown('Refusing: OS cannot read '+what+' ('+type(error).__name__+'), so it will not guess '
                                 'a profile. Name one explicitly with --profile.') from None


def _profiles():
    """Every profile folder with Orca state, from a complete listing: an unreadable entry refuses, never hides.
    A profile made by a current Orca has only profile-state.db; an older one can have only orca-data.json."""
    import ce_orca_window
    try:
        with os.scandir(PROFILES) as listing:names=sorted(entry.name for entry in listing if not entry.name.startswith('.'))
    except FileNotFoundError:return {}
    except OSError as error:_refuse_unread('the Orca profiles under '+str(PROFILES),error)
    found={}
    for name in names:
        for path in (PROFILES/name/'profile-state.db',PROFILES/name/'orca-data.json'):
            try:os.stat(path)
            except (FileNotFoundError,NotADirectoryError):continue      # with neither file: not a profile folder
            except OSError as error:_refuse_unread('the Orca profile '+name,error)
            found[name]=path
            break
    return found


def _active_profile():
    """The index's active profile id; None only when the index does not exist."""
    import ce_orca_window
    try:raw=PROFILE_INDEX.read_text()
    except FileNotFoundError:return None
    except OSError as error:_refuse_unread('the Orca profile index '+str(PROFILE_INDEX),error)
    try:document=json.loads(raw)
    except ce_orca_window.UNREADABLE as error:_refuse_unread('the Orca profile index '+str(PROFILE_INDEX),error)
    if not isinstance(document,dict):
        _refuse_unread('the Orca profile index '+str(PROFILE_INDEX),ValueError('not an object'))
    active=document.get('activeProfileId')
    if active is not None and not isinstance(active,str):
        _refuse_unread('the Orca profile index '+str(PROFILE_INDEX),ValueError('activeProfileId is not text'))
    return active or None


def set_workspace_default(target,profile=None):
    """Whether Orca's own default worktree folder is `target`. Refuses when it is not: OS cannot set it."""
    require_host(DEV_HOST)
    target=str(target)
    if not pathlib.Path(target).is_absolute() or '..' in pathlib.Path(target).parts:
        raise ValueError('Refusing a non-absolute or traversing workspace root: '+target)
    if not orca_workspace_root_ok(target,config(),HOME):
        raise ValueError('Refusing '+target+': it is outside the approved worktree layout. Use a registered '
                         'worktree base.')
    from ce_orca_status_prune import workspace_settings
    folder=profile_path(profile).parent
    try:current=workspace_settings(folder/'profile-state.db')['settings'].get('workspaceDir')
    except (OSError,ValueError,subprocess.SubprocessError) as error:
        raise ValueError('Refusing: OS cannot read the settings of Orca profile '+folder.name+' ('
                         +type(error).__name__+'). Nothing was changed.') from None
    if current==target:
        echo('Already '+target+' in profile '+folder.name+'; nothing to change.')
        return 0
    raise ValueError('Nothing was changed: Orca profile '+folder.name+' uses '+repr(current)+', not '+repr(target)+'. '
                     +UNSETTABLE)


def workspace_verdict(roots, home=HOME):
    """Grade the locally visible workspace roots. Returns (level, check, detail).

    Three facts, in the order that evidence outranks inference: content actually sitting
    in a root outside the approved layout is a FAIL; a root outside the approved layout some registered repo
    can still fall back to is a WARN; a root outside the approved layout that is empty and unreachable is
    an INFO, because Orca offers no supported way to clear it and a warning nobody can
    act on is a warning people learn to skip. The doctor and the console both call this
    rather than re-deriving it: a second copy of the rule would drift from the first.
    """
    check='orca-workspace-writable'
    def names(rs):return '; '.join(r['path']+' ('+r['source']+')' for r in rs)
    stranded=[r for r in roots if not r['usable'] and r['in_use']]
    empty=[r for r in roots if not r['usable'] and not r['in_use']]
    if stranded:
        return ('FAIL',check,'Workspace content exists in a root outside the approved layout: '+names(stranded)
                +'. Give the repo an explicit worktree base under '+str(home/'worktrees')
                +' with `orca project setup-update --worktree-base-path`; keep the registered workspace convention.')
    reachable=[r for r in empty if r['reachable']]
    if reachable:
        return ('WARN',check,'This host\'s own Orca profile names a workspace root outside the approved layout: '+names(reachable)
                +'. Nothing is stranded there yet, but a registered repo carries no explicit worktree base and would '
                'fall back to it. Give that repo one under '+str(home/'worktrees')
                +' with `orca project setup-update --worktree-base-path`; keep the registered workspace convention.')
    if empty:
        return ('INFO',check,'This host\'s own Orca profile still names '+names(empty)
                +', which is outside the approved worktree layout. Inert, not a fault: no registered repo resolves a worktree onto '
                'it, because each carries an explicit worktree base, and nothing is stranded there. '+UNSETTABLE
                +' A remote client\'s hostSettingOverrides[...].defaultWorktreeLocation is authoritative for remote '
                'worktrees and is not readable here.')
    if roots:
        return ('PASS',check,'Locally visible workspace root(s) usable: '+'; '.join(r['path'] for r in roots))
    return ('NOT_TESTED',check,'Orca\'s own default worktree folder is unknown: the profile database could not be read here, or it '
            'names no worktree folder. Run in an owner shell; if this is one, check Orca Settings > General > Workspace folder.')


def _guard(capability):
    """Refuse a policy operation the workspace contract blocks. Reconcile is never
    blocked by the drift it exists to repair; generation is blocked only by a broken
    layout or mutable authority; activation also by broken invariant policy."""
    import ce_project_contract as contract
    contract.enforce(capability)


def write_policy(*, unattended=False):
    with management():
        lifecycle_guard()
        return _write_policy(unattended=unattended)


def _write_policy(*, unattended=False):
    _guard('workspace_policy_generation')
    # Exclude concurrent registry writers while the policy is generated.
    with lock('/run/ce-workspace.lock'):
        return _write_project_policy(unattended=unattended)


def remember_legacy_project_policy(cfg):
    """Keep exact pre-reconcile output in the existing drift ledger, including
    across a release retry after config reconciliation has already succeeded."""
    import ce_manage
    from ce_policy import PROJECT_FILE,agent_paths
    if DROP.is_symlink():raise ValueError('Unexpected service drop-in directory symlink '+str(DROP))
    path=DROP/PROJECT_FILE
    text='[Service]\n'+''.join('ReadWritePaths='+p+'\n' for p in agent_paths(cfg,HOME))
    if not path.is_symlink() and path.is_file() and path.read_text()==text:
        _project_policy_admission()
        ce_manage.managed_write(path,text,writer=atomic)


def _policy_check():
    import ce_orca_window
    ce_orca_window.lifecycle_check(mutating=True)


def _project_policy_admission():
    import ce_orca_window
    grant=ce_orca_window.lifecycle()
    if grant is not None and grant.crossed:
        raise ValueError('policy_post_stop_write_refused')
    _policy_check()
    return grant


def _policy_unlink(path):
    _policy_check()
    path.unlink(missing_ok=True)


def _policy_directory(path, *, owner=False):
    if path.is_symlink():raise ValueError('Unexpected policy directory symlink '+str(path))
    identity=uidgid() if owner else None
    _policy_check()
    path.mkdir(parents=True,exist_ok=True,**({'mode':0o700} if owner else {}))
    if owner:
        _policy_check()
        os.chown(path,*identity)
        _policy_check()
        os.chmod(path,0o700)


def retired_dropin_known_hashes(cfg=None, recorded=None) -> dict[str, set[str]]:
    """Known stock SHA-256 digests for retired Orca service drop-ins (exact match with _write_project_policy)."""
    import hashlib
    from ce_policy import agent_paths
    cfg = config() if cfg is None else cfg
    known = {
        '10-ce-security.conf': {'db4f59b0d0dd16edab4363a16a7e91032219c6f9263734ccc975487dd39393d7'},
        '20-ce-runtime.conf': {'826276ab4b7d872e84abd83720f6daa583ceb8fc82b2381b090928712367faa1'},
        '50-ce-projects.conf': {hashlib.sha256(('[Service]\n' + '\n'.join(
            'ReadWritePaths=' + path for path in agent_paths(cfg, HOME)) + '\n').encode()).hexdigest()},
    }
    if isinstance(recorded, dict) and recorded.get(str(DROP / '50-ce-projects.conf')):
        known['50-ce-projects.conf'].add(recorded[str(DROP / '50-ce-projects.conf')])
    return known


def replace_targets(ledger: dict) -> tuple[dict[str, str], dict[str, set[str]]]:
    """Read-only exact Orca managed unit and retired drop-in REPLACE targets."""
    docs: dict[str, str] = {}
    retired: dict[str, set[str]] = {}
    if (ORCA_ROOT / 'current/AppRun').is_file():
        unit_path = str(UNIT)
        if unit_path in ledger or UNIT.exists():
            docs[unit_path] = _unit_template()
    known = None
    for name in RETIRED_ORCA_DROPINS:
        dropin = DROP / name
        try:
            os.lstat(dropin)
        except FileNotFoundError:
            continue
        if known is None:
            known = retired_dropin_known_hashes(recorded=ledger)
        retired[str(dropin)] = set(known[name])
    return docs, retired


def _write_project_policy(*, unattended=False):
    """Prepare policy before a stop; each actual mutation uses its live fence.

    Policy generation has no dependency on the selected Orca binary. After an
    operation crosses its first stop, this writer is closed even inside a valid
    lifecycle effect: forward/prior starts only verify the prepared policy.
    """
    grant=_project_policy_admission()
    unattended=unattended or grant is not None
    _guard('workspace_policy_generation')
    cfg=config();wanted=orca_dropins(cfg,HOME)
    if not (ORCA_ROOT/'current/AppRun').is_file():raise ValueError('Install Orca first.')
    if DROP.is_symlink():raise ValueError('Unexpected service drop-in directory symlink '+str(DROP))
    before={}
    for path in [UNIT]+[DROP/n for n in (*wanted,*RETIRED_ORCA_DROPINS)]:
        if path.is_symlink():raise ValueError('Unexpected service symlink '+str(path))
        if path.exists() and not stat.S_ISREG(path.stat().st_mode):
            raise ValueError('Expected a regular service policy file: '+str(path))
        before[path]=path.read_text() if path.exists() else None
    unit_text=_unit_template()
    import ce_manage
    import hashlib
    from ce_policy import agent_paths
    ledger=ce_manage.STATE
    ledger_before=ledger.read_text() if ledger.exists() else None
    recorded=json.loads(ledger_before) if ledger_before is not None else {}
    # Refuse all unattended drift BEFORE directory, backup, mode or file effects.
    current=before[UNIT]
    if (unattended and current is not None and current!=unit_text
            and hashlib.sha256(current.encode()).hexdigest()!=recorded.get(str(UNIT))):
        raise ValueError('policy_drift')
    known={'10-ce-security.conf':{'db4f59b0d0dd16edab4363a16a7e91032219c6f9263734ccc975487dd39393d7'},
           '20-ce-runtime.conf':{'826276ab4b7d872e84abd83720f6daa583ceb8fc82b2381b090928712367faa1'},
           '50-ce-projects.conf':{hashlib.sha256(('[Service]\n'+'\n'.join(
               'ReadWritePaths='+path for path in agent_paths(cfg,HOME))+'\n').encode()).hexdigest()}}
    known['50-ce-projects.conf'].add(recorded.get(str(DROP/'50-ce-projects.conf')))
    for name in RETIRED_ORCA_DROPINS:
        old=before[DROP/name]
        if old is not None and hashlib.sha256(old.encode()).hexdigest() not in known[name]:
            if unattended:raise ValueError('policy_drift')
            from ce_manage import diff_text
            print(diff_text(old,'',str(DROP/name)),file=sys.stderr)
            confirm('Remove hand-edited retired Orca policy '+str(DROP/name)+'? A rollback copy will be retained.','REPLACE')
    for path in (HOME/'.orca',HOME/'.orca/agent-hooks',HOME/'.local/share/pki'):
        _policy_directory(path,owner=True)
    _policy_directory(DROP)
    backup=ROLLBACK/('orca-'+str(time.time_ns()))
    _policy_check();backup.mkdir(parents=True,mode=0o700)
    for path,old in before.items():
        if old is not None:atomic(backup/path.name,old,0o600)
    written={};removed=set()
    def write(path,text,mode=0o644):
        atomic(path,text,mode)
        written[pathlib.Path(path)]=text
    try:
        ce_manage.managed_write(UNIT,unit_text,writer=write,unattended=unattended)
        for name in RETIRED_ORCA_DROPINS:
            path=DROP/name
            _policy_unlink(path)
            if before[path] is not None:removed.add(path)
        entries=json.loads(ledger.read_text()) if ledger.exists() else {}
        retired=[key for key in (str(DROP/name) for name in RETIRED_ORCA_DROPINS) if key in entries]
        if retired:
            for key in retired:del entries[key]
            write(ledger,json.dumps(entries,indent=2)+'\n',0o600)
        for name,text in wanted.items():write(DROP/name,text)
        run(['systemctl','daemon-reload']);run(['systemd-analyze','verify',str(UNIT)])
        loaded=status(check_running=False)
        if not loaded['inspected']:raise ValueError('Cannot verify trusted-owner policy: '+loaded['detail'])
        if loaded['errors']:raise ValueError('Trusted-owner policy rejected: '+'; '.join(loaded['errors']))
    except BaseException:
        changed=False
        for path,old in before.items():
            if path not in written and path not in removed:continue
            # Never overwrite a late owner edit that this invocation did not write.
            if path in written and (not path.exists() or path.read_text()!=written[path]):continue
            if path in removed and path.exists():continue
            if old is None:_policy_unlink(path)
            else:atomic(path,old)
            changed=True
        if ledger in written and ledger.exists() and ledger.read_text()==written[ledger]:
            if ledger_before is None:_policy_unlink(ledger)
            else:atomic(ledger,ledger_before,0o600)
        if changed:run(['systemctl','daemon-reload'])
        raise
    return generation([unit_text]+[wanted[name] for name in sorted(wanted)])


def stage():
    with management():
        lifecycle_guard()
        return _stage()


def _stage():
    """Install new Orca policy without interrupting the running invocation."""
    require_host(DEV_HOST)
    _guard('workspace_policy_reconcile')
    gen=write_policy()
    atomic(PENDING,json.dumps({'schema_version':1,'staged_at':iso_now().isoformat(),
                               'boot_id':boot_id(),
                               'generation':gen},indent=2)+'\n',0o644)
    active=capture(['systemctl','is-active',ORCA_UNIT])[0]==0
    echo('Orca policy staged (generation '+gen+').')
    if active:
        echo('The running invocation continues on its previous policy; no session was interrupted.')
        echo('Activate when you choose to drain: sudo omctl host orca activate apply')
    else:
        echo('Service is not running. Start it with sudo omctl host orca start apply.')
    return gen


def reconcile(apply=False, *, _pre_stop=False, _unattended=False):
    if not apply:
        marker=pending_view()
        if marker:
            problem=_stale_retirement_problem(marker)
            if problem is None:
                echo('PLAN ONLY: retire stale Orca activation marker (generation '+marker['generation']
                     +') without stopping Orca or requiring DRAINED.')
                echo('Repeat with apply at the end: sudo omctl host orca reconcile apply')
                return
            echo('Live marker retirement is blocked. '+problem)
        echo('Generate trusted-owner Orca policy and remove the three legacy confinement drop-ins.')
        echo('Credentials and project data are preserved.')
        return
    require_host(DEV_HOST)
    if capture(['systemctl','is-active',ORCA_UNIT])[0]==0 and not _pre_stop:
        result=retire_stale_pending()
        if result['status']=='retired':
            echo('Retired stale Orca activation marker (generation '+result['generation']
                 +'); the running invocation was not interrupted.')
            return
        problem=result.get('problem')
        raise ValueError('Orca is running. '+('Live marker retirement is blocked. '+problem+' ' if problem else '')
                         +'Use omctl host orca stage apply to install policy without interruption, or drain and stop it first. Reconcile does not stop it for you.')
    echo('Generate trusted-owner Orca policy and remove the three legacy confinement drop-ins.')
    echo('Credentials and project data are preserved.')
    _guard('workspace_policy_reconcile')
    write_policy(unattended=_unattended)
    if _pre_stop:
        echo('Orca policy prepared; the running invocation was not interrupted.')
    else:
        _policy_check()
        PENDING.unlink(missing_ok=True)
        echo('Orca configuration reconciled, but not started. Run omctl host orca start apply.')


def activate_now(action='restart', window=None):
    import ce_orca_resume
    import ce_orca_window
    from ce_admin_exec import StepError
    from ce_orca_maintenance import Busy, WaitExpired
    from ce_orca_update import _DRAIN_PRE_STOP_CODES
    try:
        return _activate_now(action, window)
    except BaseException as error:
        grant = ce_orca_window.lifecycle()
        pre_stop = (
            (grant is None or not grant.crossed)
            and (isinstance(error, (Busy, WaitExpired))
                 or (isinstance(error, StepError) and error.code in _DRAIN_PRE_STOP_CODES))
        )
        if not pre_stop:
            ce_orca_resume.hold_owed('activation_unverified')
        raise


def _activate_now(action='restart', window=None):
    """Verify policy, (re)start the service, wait for readiness, clear any pending marker.

    Starting or restarting loads whatever policy is on disk, so once this returns the
    marker's claim — that the running invocation predates the staged policy — is no
    longer true, whichever verb got us here. Callers hold the management lock; this
    never takes it, because ce_core.lock() is not reentrant within one process.
    `window` is the owner-authorized Orca window this restart ends (ce_orca_window.step):
    its stopped and after parts are written here."""
    lifecycle_guard()
    import ce_orca_window
    if action == 'start' and ce_orca_window.service_state()[0] == 'up':
        return latest_ready()
    _guard('orca_activation')
    st=status(check_running=False)
    if not st['inspected']:raise ValueError('Cannot verify Orca policy before start: '+st['detail'])
    if st['errors']:raise ValueError('Run omctl host orca reconcile apply first: '+'; '.join(st['errors']))
    was_pending=bool(pending())
    import ce_stage_d
    ce_stage_d.assert_no_hold('host.orca.' + action)
    run(['systemctl','enable','orca-serve.service'])
    # The fixed DRAINED port already checks lifecycle authority before its last census.
    runner=_native_run if action=='restart' and ce_orca_window.drain_stop_port(window) else run
    effect=ce_orca_window.unit('start' if action=='start' else 'restart', runner=runner, window=window)
    window=effect['window']
    with ce_orca_window.lifecycle_effect('acceptance'):
        for _ in range(30):
            try:ready=latest_ready();break
            except ValueError:time.sleep(2)
        else:raise ValueError('No readiness record within 60 seconds; inspect status, not historical ready messages.')
        live=status(allow_pending=False)
        if not live['inspected'] or live['errors'] or live.get('limitations'):
            raise ValueError('Trusted-owner Orca activation not verified: '+
                             ('; '.join(live['errors']+live.get('limitations',[])) or live.get('detail','')))
        ce_orca_window.lifecycle_check(mutating=True)
        record_generation(action)
        ce_orca_window.after(window,ready.get('runtimeId'))
        ce_orca_window.settle_start(ready.get('runtimeId'))
        if was_pending:
            ce_orca_window.lifecycle_check(mutating=True)
            PENDING.unlink(missing_ok=True)
            echo('Staged Orca policy activated; no activation is pending.')
        # daemon-reload removed the old stop hook. Its devpts state can remain in
        # PID1's mount namespace, but the verified trusted invocation does not use it.
        # A hygiene failure must not demand another disruptive activation.
        from ce_owner_pts import BASE,HELPER
        try:
            ce_orca_window.lifecycle_check(mutating=True)
            run(['/usr/bin/nsenter','--mount=/proc/1/ns/mnt','--','/usr/bin/python3','-I',
                 HELPER,'cleanup',ORCA_UNIT])
        except (OSError,ValueError,subprocess.SubprocessError) as error:
            echo('WARNING: Orca activation verified; legacy PTY cleanup failed ('+str(error)+'). '
                 'State retained for inspection. Inspect: sudo ls -la '+str(BASE/ORCA_UNIT))
        return ready


def stale_pending_marker(st=None, policy=None, *, marker=None):
    """The marker if the running invocation proves it stale. The updater verifies policy files separately."""
    if marker is None:
        marker=pending() if st is None else st.get('pending_activation')
    return marker if _stale_pending_problem(marker,st,policy) is None else None


_PREVIOUS_POLICY='The running invocation still uses the previous policy.'


def _stale_pending_problem(marker, st=None, policy=None):
    """Explain the first missing proof about the running invocation, or return None."""
    if not _valid_pending_marker(marker):
        return 'The activation marker could not be verified. Check sudo omctl host orca status --json.'
    if st is None:
        try:st=status()
        except (OSError,ValueError,KeyError):st=None
    if not isinstance(st,dict) or st.get('inspected') is not True or not isinstance(st.get('service'),dict):
        return 'Service state could not be inspected. Check sudo omctl host orca status.'
    if st['service'].get('ActiveState')!='active':
        return 'Service state does not show an active invocation.'
    if st.get('errors'):
        return 'Effective service policy has errors. Check sudo omctl host orca status.'
    ctx=st.get('context')
    if (st.get('namespace_init')=='unknown' or st.get('namespace_problem') or not isinstance(ctx,dict)
            or 'error' in ctx or type(ctx.get('no_new_privileges')) is not int or ctx['no_new_privileges']!=0):
        return 'The Orca server process needs verified NNP=0. Check sudo omctl host orca status.'
    st_inv=st['service'].get('InvocationID')
    if not isinstance(st_inv,str) or not st_inv:
        return 'systemd did not report the active service InvocationID. Check sudo omctl host orca status.'
    if policy is None:
        try:policy=policy_state()
        except (OSError,ValueError,KeyError):pass
    running=policy.get('running') if isinstance(policy,dict) else None
    run_inv=running.get('invocation_id') if isinstance(running,dict) else None
    if run_inv and run_inv!=st_inv:
        return 'The policy read and service status report different InvocationIDs. Recheck sudo omctl host orca status.'
    if isinstance(running,dict) and running.get('recorded_invocation_id'):
        return ('The recorded policy generation belongs to a different InvocationID and the active generation '
                'could not be verified from the start time. Check sudo omctl host orca status.')
    if run_inv==st_inv and policy.get('state')=='PENDING_ACTIVATION':
        return _PREVIOUS_POLICY
    gen=marker['generation']
    if (not isinstance(policy,dict) or policy.get('state')!='CURRENT' or policy.get('active') is not True
            or policy.get('disk')!=gen or policy.get('expected')!=gen
            or not isinstance(running,dict) or running.get('active') is not True or running.get('generation')!=gen
            or not isinstance(run_inv,str) or run_inv!=st_inv):
        return 'The staged generation could not be verified against the active invocation and the generated policy on disk.'
    return None


def _stale_retirement_problem(marker, st=None, *, retiring=False):
    """Require the same live and on-disk policy proof for notices, plans and retirement."""
    import ce_orca_update
    problem=_stale_pending_problem(marker,st)
    if problem is not None:return problem
    if retiring and not ce_orca_update._MANAGEMENT_DEPTH:
        raise ValueError('Retiring a stale Orca activation marker requires the Orca management lock.')
    try:
        ce_orca_update.verify_policy_files()
    except (OSError,ValueError,KeyError):
        if retiring:raise  # Updaters distinguish verification failures from genuinely pending policy.
        return ('Policy files or systemd\'s loaded drop-ins could not be verified. '
                'Use sudo for the readback and review the unit and loaded DropInPaths for drift.')
    return None


def retire_stale_pending():
    """Freshly prove stale, verify immutable policy and exact loaded drop-ins, unlink PENDING,
    and journal its generation with management() already held."""
    import syslog
    marker=pending()
    if not marker:return {'status':'absent','generation':None}
    problem=_stale_retirement_problem(marker,retiring=True)
    if problem is not None:
        return {'status':'not_stale','generation':marker['generation'],'problem':problem}
    gen=marker['generation']
    _policy_check()
    try:PENDING.unlink()
    except FileNotFoundError:return {'status':'absent','generation':None}
    try:
        syslog.openlog('omctl',0,syslog.LOG_DAEMON)
        syslog.syslog(syslog.LOG_INFO,'Retired stale Orca activation marker (generation '+gen
                      +'): running invocation already uses this generation with NNP=0.')
    except OSError:pass
    return {'status':'retired','generation':gen}


def pending_notice(st):
    marker=st.get('pending_activation')
    if isinstance(marker,dict) and marker.get('state')=='unknown':
        return ('PENDING ACTIVATION UNKNOWN: '+str(marker.get('detail') or 'OS cannot read the pending Orca activation marker.')
                +(' Check with sudo omctl host orca status --json.' if 'status --json' not in str(marker.get('detail')) else ''))
    label='Policy staged at '+local_time(marker.get('staged_at'))+' (generation '+str(marker.get('generation'))+'); '
    if not st.get('service',{}).get('ActiveState'):
        return 'STAGED POLICY: '+label+'service state could not be inspected. Check sudo omctl host orca status.'
    if st['service'].get('ActiveState')!='active':
        return 'STAGED POLICY: '+label+'the next start loads these settings.'
    ctx=st.get('context') or {}
    server_ok=st.get('namespace_init')!='unknown' and not st.get('namespace_problem')
    if server_ok and type(ctx.get('no_new_privileges')) is int and ctx.get('no_new_privileges')==0 and 'error' not in ctx:
        problem=_stale_retirement_problem(marker,st)
        if problem is None:
            return ('STALE ACTIVATION MARKER: '+label+'the running invocation already uses this generation with NNP=0; '
                    'no restart is needed. Retire it with sudo omctl host orca reconcile apply.')
        if problem!=_PREVIOUS_POLICY:
            return 'STAGED POLICY: '+label+'live marker retirement is blocked. '+problem
    elif not server_ok or ctx.get('no_new_privileges')!=1 or 'error' in ctx:
        return 'STAGED POLICY: '+label+'the running policy could not be inspected. Check sudo omctl host orca status before scheduling activation.'
    return 'PENDING ACTIVATION: '+label+'the running invocation still uses the previous policy. Run sudo omctl host orca activate apply when you can drain.'


class NoReadiness(ValueError):
    """The current invocation's journal holds no orca_server_ready record (not yet written, or rotated away)."""


def latest_ready():
    rc,inv=capture(['systemctl','show','orca-serve.service','-p','InvocationID','--value'])
    if rc or not inv:raise ValueError('No current Orca invocation.')
    # Root (a CE operation unit) reads the journal itself: sudo inside NoNewPrivileges cannot run.
    read=['journalctl'] if os.geteuid()==0 else ['sudo','-n','journalctl']
    rc,out=capture(read+['_SYSTEMD_INVOCATION_ID='+inv,'--no-pager','-o','cat'],timeout=15)
    if rc:raise ValueError('Cannot read current Orca startup journal.')
    records_=[]
    for l in out.splitlines():
        try:
            d=json.loads(l)
            if d.get('type')=='orca_server_ready' and d.get('schemaVersion')==1:records_.append(d)
        except (ValueError,AttributeError):pass
    if not records_:raise NoReadiness('No readiness record for the CURRENT invocation yet.')
    return records_[-1]


def _orca_json(argv):
    """One read-only orca-ide call as the owner, its JSON result, or ValueError with Orca's words."""
    p=run(['orca-ide',*argv,'--json'],check=False,timeout=60,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    try:
        data=json.loads(p.stdout)
        if p.returncode==0 and data.get('ok'):return data['result']
    except (ValueError,TypeError,AttributeError):pass
    raise ValueError('orca '+' '.join(argv)+' did not answer ('+((p.stderr or p.stdout or '').strip().splitlines() or [''])[-1][:160]
                     +'). Is Orca running? sudo omctl host orca status')


def repos_plan():
    """What `host orca repos` would do: add every cloned registered project Orca does not list, and
    give every project setup under ~/dev the worktree base ~/worktrees, which `orca repo add` does not set."""
    from ce_project_create import cloned
    base=str(HOME/'worktrees')
    listed={r.get('path') for r in _orca_json(['repo','list']).get('repos',[])}
    registered={str(HOME/'dev'/repo) for repo in config()['repos']}
    add,not_cloned=[],[]
    for path in sorted(registered):
        if path in listed:continue
        (add if cloned(pathlib.Path(path)) else not_cloned).append(path)
    setups=_orca_json(['project','setups']).get('setups',[])
    # Only registered projects, and only a base that was never set: one the owner chose stays.
    fix=[{'setup':s['id'],'path':s.get('path')} for s in setups
         if s.get('path') in registered and not s.get('worktreeBasePath')]
    other=[{'path':s.get('path'),'worktree_base':s.get('worktreeBasePath')} for s in setups
           if s.get('path') in registered and s.get('worktreeBasePath') and s.get('worktreeBasePath')!=base]
    return {'add':add,'fix':fix,'not_cloned':not_cloned,'other_base':other,'worktree_base':base}


def _own_checkout(path):
    """Only the exact registered clone. Never load Git includes or run checkout code."""
    from ce_core import REPO
    from ce_manage import read_regular_stable
    from ce_project_create import cloned, origin_matches, remote_name, _gh

    repo = path.name
    if (not REPO.fullmatch(repo) or repo not in config()['repos'] or path != HOME/'dev'/repo
            or path.resolve(strict=True) != path or not cloned(path)):
        return False
    git_config = path/'.git/config'
    original, raw = read_regular_stable(git_config, require_single_link=True)
    if raw is None:
        return False
    parsed = subprocess.run(['git', 'config', '--file', '-', '--no-includes', '--null', '--list'],
                            input=raw, capture_output=True, cwd=HOME, timeout=5)
    if parsed.returncode:
        return False
    entries = [line.partition('\n') for line in parsed.stdout.decode().split('\0') if line]
    if any(key.startswith(('include.', 'includeif.', 'url.')) for key, _, _ in entries):
        return False
    origins = [value for key, _, value in entries if key == 'remote.origin.url']
    if len(origins) != 1 or not origin_matches(origins[0], repo):
        return False
    # A transferred repository can still answer at the old URL.
    rc, output = _gh('repo', 'view', remote_name(repo), '--json', 'nameWithOwner')
    remote = json.loads(output) if not rc else None
    if not isinstance(remote, dict) or remote.get('nameWithOwner') != remote_name(repo):
        return False
    current, data = read_regular_stable(git_config, require_single_link=True)
    return (current is not None and os.path.samestat(original, current) and data == raw
            and path.resolve(strict=True) == path and cloned(path))


def _claude_trust(source, checkout):
    """Splice one missing member. Decode keys and skip complete values, including nested objects."""
    from ce_agent_questions import unique

    decoder = json.JSONDecoder(object_pairs_hook=unique)
    obj = decoder.decode(source)
    pos = len(source) - len(source.lstrip())
    keys = ('projects', checkout, 'hasTrustDialogAccepted')
    for index, key in enumerate(keys):
        if not isinstance(obj, dict):
            raise ValueError('Invalid Claude project settings.')
        pos += 1  # opening brace
        if key not in obj:
            value = True
            for child in reversed(keys[index+1:]):
                value = {child: value}
            member = json.dumps({key: value}, separators=(',', ':'))[1:-1]
            return source[:pos] + member + (',' if obj else '') + source[pos:]
        if index == len(keys) - 1:
            return source  # false is an explicit refusal
        for _ in obj:
            pos = json.decoder.WHITESPACE.match(source, pos).end()
            name, end = decoder.raw_decode(source, pos)
            pos = json.decoder.WHITESPACE.match(source, source.index(':', end) + 1).end()
            if name == key:
                obj = obj[key]
                break
            _, end = decoder.raw_decode(source, pos)
            pos = source.index(',', end) + 1


def _codex_trust(source, checkout):
    """Only accept an insertion if parsing proves exactly the intended change."""
    import re, tomllib

    expected = tomllib.loads(source)
    projects = expected.setdefault('projects', {})
    if not isinstance(projects, dict) or not isinstance(projects.get(checkout, {}), dict):
        raise ValueError('Invalid Codex project settings.')
    new = checkout not in projects
    entry = projects.get(checkout, {})
    if 'trust_level' in entry:
        return source if entry['trust_level'] == 'trusted' else None
    key = json.dumps(checkout)
    line = 'trust_level = "trusted"'
    # A sealed inline table needs its new member inside the braces.
    parent = projects if new else entry
    inline = (key + ' = {' + line + '}' if new else line) + (', ' if parent else '')
    entry['trust_level'] = 'trusted'
    projects[checkout] = entry

    def insertions():
        if new:
            yield len(source), '\n[projects.' + key + ']\n' + line + '\n'
        else:
            for header in re.finditer(r'(?m)^[ \t]*\[.*$', source):
                if checkout in header[0]:
                    yield header.end(), '\n' + line + '\n'
        name = 'projects' if new else re.escape(checkout)
        for match in re.finditer(name + r"""["']?[ \t]*=[ \t]*\{""", source):
            yield match.end(), inline

    for offset, addition in insertions():
        candidate = source[:offset] + addition + source[offset:]
        try:
            if tomllib.loads(candidate) == expected:
                return candidate
        except tomllib.TOMLDecodeError:
            continue
    raise ValueError('Cannot safely extend the existing Codex project table.')


@contextlib.contextmanager
def _claim_settings(directory, path, original, raw, stage):
    """Verify the entry we actually moved. A new save always wins the live name."""
    from ce_manage import _read_regular_at, _renameat2, _RENAME_NOREPLACE

    ours, updated = _read_regular_at(directory, stage, path, require_single_link=True)
    published = False

    def verify():
        # A writer with an open descriptor can still change the moved inode.
        prior, saved = _read_regular_at(directory, held, path, require_single_link=True)
        if prior is None or not os.path.samestat(original, prior) or saved != raw:
            raise ValueError('Settings changed while adding trust: ' + str(path))
        if published:
            active, data = _read_regular_at(directory, path.name, path, require_single_link=True)
            if active is None or not os.path.samestat(ours, active) or data != updated:
                raise ValueError('Settings changed while publishing trust: ' + str(path))

    def publish():
        nonlocal published
        _renameat2(directory, stage, path.name, _RENAME_NOREPLACE)
        published = True
        os.fsync(directory)

    held = stage + '.prior'
    _renameat2(directory, path.name, held, _RENAME_NOREPLACE)
    try:
        verify()
        yield publish, verify
    except BaseException:
        # A later file conflicted. Withdraw our own grant only, never a later save.
        if published:
            undo = stage + '.undo'
            _renameat2(directory, path.name, undo, _RENAME_NOREPLACE)
            try:
                live, data = _read_regular_at(directory, undo, path, require_single_link=True)
                if live is None or not os.path.samestat(ours, live) or data != updated:
                    raise ValueError('Concurrent save retained. Earlier settings at ' + str(path.with_name(held)))
            except BaseException:
                _renameat2(directory, undo, path.name, _RENAME_NOREPLACE)
                raise
            os.unlink(undo, dir_fd=directory)
        try:
            _renameat2(directory, held, path.name, _RENAME_NOREPLACE)
        except OSError:
            raise ValueError('Settings changed again. Earlier save retained at ' + str(path.with_name(held))) from None
        raise
    else:
        os.unlink(held, dir_fd=directory)


def _publish_settings(changes):
    """Stage all edits before claiming any name. Never exchange an unchecked file for a grant."""
    import secrets
    from ce_browser import _write_new
    from ce_manage import MAX_MANAGED_BYTES, _open_parent_nofollow

    def discard(directory, stage):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(stage, dir_fd=directory)

    with contextlib.ExitStack() as stack:
        staged = []
        for path, (original, raw, updated) in changes.items():
            if updated.encode() == raw:
                continue
            if len(updated.encode()) > MAX_MANAGED_BYTES:
                raise ValueError('Updated settings exceed maximum inspectable size: ' + str(path))
            directory = _open_parent_nofollow(path)
            stack.callback(os.close, directory)
            stage = '.' + path.name + '.ce-' + secrets.token_hex(12)
            _write_new(directory, stage, updated, (os.getuid(), os.getgid()))
            stack.callback(discard, directory, stage)
            staged.append((directory, path, original, raw, stage))
        commits = [stack.enter_context(_claim_settings(*change)) for change in staged]
        for publish, _ in commits:
            publish()
        for _, verify in commits:
            verify()


def _trust_checkout(path):
    from ce_manage import _open_parent_nofollow, read_regular_stable

    try:
        if not _own_checkout(path):
            return
    except (ValueError, OSError, RuntimeError, subprocess.TimeoutExpired):
        return  # An unavailable origin or owner grants nothing.
    checkout = str(path)
    source = HOME/'.local/state/codex/config.toml'
    managed = HOME/'.config/orca/codex-runtime-home/home/config.toml'
    claude = HOME/'.local/state/claude/.claude.json'

    with contextlib.ExitStack() as stack:
        # Claude takes this directory lock around its own read/modify/replace.
        paths = [source, managed]
        try:
            directory = _open_parent_nofollow(claude)
        except FileNotFoundError:
            print('Skipping missing Claude settings directory.', file=sys.stderr)
        else:
            stack.callback(os.close, directory)
            lock_name = claude.name + '.lock'
            os.mkdir(lock_name, 0o700, dir_fd=directory)
            stack.callback(os.rmdir, lock_name, dir_fd=directory)
            paths.append(claude)

        files = {file: read_regular_stable(file, require_single_link=True) for file in paths}
        # Orca rebuilds its copy from the source. Do not seed over recoverable settings.
        if not (files[source][1] or b'').strip() and files[managed][0] is not None:
            print('Recover the missing or blank Codex source before adding trust.', file=sys.stderr)
            return
        changes = {}
        refused = False
        for file, (original, raw) in files.items():
            if not raw or not raw.strip():
                if file != managed or original is not None:
                    print('Skipping missing or blank agent settings: ' + str(file), file=sys.stderr)
                continue
            transform = _claude_trust if file == claude else _codex_trust
            updated = transform(raw.decode(), checkout)
            if updated is None:
                refused = True
            else:
                changes[file] = original, raw, updated
        if refused:  # A refusal in either Codex file applies to both.
            changes.pop(source, None)
            changes.pop(managed, None)
        _publish_settings(changes)


def repos_apply():
    """The one apply of `host orca repos`: add every cloned registered project Orca does not list, then set the
    never-set worktree bases. Shared by the command and by `projects clone`/`create` (#404); as j3w1 only."""
    if os.geteuid()==0:raise ValueError('Add repositories to Orca as j3w1, not root.')
    plan=repos_plan()
    for path in plan['add']:
        _trust_checkout(pathlib.Path(path))
        _orca_json(['repo','add','--path',path])
    # Setups exist only after the repositories were added; read them again.
    plan=dict(repos_plan(),added=plan['add'])
    for fix in plan['fix']:
        _orca_json(['project','setup-update','--setup',fix['setup'],'--worktree-base-path',plan['worktree_base']])
    plan['fixed']=plan.pop('fix');plan['fix']=[]
    return plan


def repos(apply=False,as_json=False):
    if os.geteuid()==0:raise ValueError('Add repositories to Orca as j3w1, not root.')
    plan=repos_apply() if apply else repos_plan()
    if as_json:print(json.dumps(plan,indent=2));return 0
    lines=[]
    for path in plan.get('added',[]):lines.append('added to Orca: '+path)
    for fix in plan.get('fixed',[]):lines.append('worktree base set to '+plan['worktree_base']+': '+str(fix['path']))
    for path in plan['add']:lines.append('would add to Orca: '+path)
    for fix in plan['fix']:lines.append('would set the worktree base of '+str(fix['path'])+' to '+plan['worktree_base'])
    for path in plan['not_cloned']:lines.append('not cloned yet, so not added: '+path+' (omctl projects clone --all apply)')
    for o in plan.get('other_base',[]):lines.append('left as you set it: '+str(o['path'])+' uses '+str(o['worktree_base']))
    if not lines:lines.append('Every cloned registered project is in Orca with its worktree base '+plan['worktree_base']+'.')
    elif not apply and (plan['add'] or plan['fix']):lines.append('Repeat with apply at the end to make these changes.')
    echo('\n'.join(lines))
    return 0


def native_mobile_pair():
    """Use Orca's live offer; only its QR may leave memory, to the owner's stdout."""
    from ce_auth_heal import require_owner_terminal
    from ce_dev.model import Refused
    try:require_owner_terminal()
    except Refused as error:
        reasons = {
            'Run omctl auth heal apply as j3w1, not root and not through sudo.': 'requires j3w1 without sudo',
            'Credential configuration requires the owner shell. Exit the coding sandbox first.': 'requires an ordinary owner login shell outside Orca',
            'Authentication repair requires an interactive owner terminal (stdin and stdout).': 'requires interactive stdin and stdout',
        }
        reason = reasons.get(str(error), 'requires a verified owner terminal outside Orca and without sudo')
        raise Refused('omctl host orca pair --mobile ' + reason + '.') from None
    try:
        # The same source used by orca-serve-start for --pairing-address.
        result=subprocess.run(['tailscale','ip','-4'],check=False,text=True,timeout=20,
                              stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
        address=str(ipaddress.IPv4Address(result.stdout.strip()))
        if result.returncode or ipaddress.IPv4Address(address) not in ipaddress.IPv4Network('100.64.0.0/10'):
            raise ValueError('no tailnet IPv4')
    except (OSError,subprocess.SubprocessError,ValueError,TypeError):
        raise Refused('Cannot read dev Tailscale IPv4 address; no pairing offer was created.') from None
    try:
        result=subprocess.run([str(HOME/'.config/orca/cli/bin/orca'),'pair','--mobile',
                               '--address',address,'--environment','local','--json'],
                              check=False,text=True,timeout=60,stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
        if result.returncode:raise ValueError('native offer failed')
        response=json.loads(result.stdout)
        if not isinstance(response,dict):raise ValueError('invalid native response')
        offer=response['result']
        if not isinstance(offer,dict):raise ValueError('invalid native offer')
        qr=offer['qr']
        if (response.get('ok') is not True or offer.get('available') is not True
                or offer.get('scope')!='mobile' or not isinstance(qr,str) or not qr.strip()):
            raise ValueError('native QR unavailable')
    except (OSError,subprocess.SubprocessError,ValueError,KeyError,TypeError):
        raise ValueError('Orca could not provide a mobile QR; check that Orca is running and supports pair --mobile.') from None
    # Never echo/log the response, pairing URL, or native stderr (including on failure).
    sys.stdout.write(qr+'\n')
    print('No restart or mode switch: no pairing mode to leave; an unused Orca offer expires after 10 minutes.')
    return 0


def main(argv=None):
    ap=argparse.ArgumentParser(prog='omctl host orca',description=__doc__)
    ap.add_argument('action',choices=['status','reconcile','stage','activate','start','stop','restart','pair','pair-complete','skills','repos','orca-default','update','update-recover','resume-owed','retire-resume'])
    # The commands taking a second positional validate their own vocabulary.
    ap.add_argument('target',nargs='?')
    ap.add_argument('--json',action='store_true')
    ap.add_argument('--mobile',action='store_true',help='show Orca\'s native mobile QR without restarting')
    ap.add_argument('--profile',help='profile id, when more than one Orca profile exists')
    argv,applied=take_apply(argv)
    if argv[:1]==['orca-default']:ap.prog='omctl projects'    # its registered home, so errors name it
    a=ap.parse_args(argv);a.apply=applied;require_host(DEV_HOST,root=False)
    if a.mobile:
        if a.action!='pair' or a.target is not None or a.apply or a.json or a.profile is not None:
            ap.error('--mobile is only valid with pair, without a target, apply, --json or profile arguments')
        return native_mobile_pair()
    if a.action in ('update','update-recover'):
        if a.target is not None or a.profile is not None:
            ap.error('update commands take no target/profile arguments')
        from ce_orca_update import dispatch
        return dispatch(a.action,a.apply,a.json)
    if a.action=='retire-resume':
        if a.target is None or a.profile is not None or a.json:
            ap.error('retire-resume requires a window ID and accepts only the apply suffix')
        require_host(DEV_HOST)
        from ce_orca_resume import retire_manifest
        result = retire_manifest(a.target, apply=a.apply)
        echo(f'Orca resume manifest {a.target}: {result}.')
        return 0
    a.kind=a.target if a.action=='pair' else None
    if a.action=='pair' and a.target not in (None,'desktop','mobile'):
        ap.error('pair takes desktop or mobile, not '+repr(a.target))
    if a.action=='orca-default':
        if not a.target:ap.error('orca-default needs the workspace root, e.g. '+str(HOME/'worktrees'))
        return set_workspace_default(a.target,profile=a.profile)
    if a.target is not None and a.action!='pair':ap.error(a.action+' takes no positional argument')
    if a.action=='status':
        d=status()
        pend=d.get('pending_activation')
        lines=[f'{k}: {v}' for k,v in d['service'].items()]+d['errors']+d.get('limitations',[])
        if d.get('inspected') and d['service'].get('ActiveState')=='active':
            init=d.get('namespace_init')
            lines.append('Process reaper: '+('unknown ('+(d.get('namespace_problem') or 'not identified')+')'
                                             if init=='unknown' else init
                                             or 'none (host PID namespace)'))
        if not d['inspected']:lines.append('NOT INSPECTED: '+d['detail'])
        if pend:lines.append(pending_notice(d))
        for wr in d.get('workspace_roots') or []:
            if wr['usable']:continue
            if not wr['reachable']:
                lines.append('WORKSPACE ROOT INERT: profile '+wr['profile']+' still names '+wr['path']
                             +' ('+wr['source']+'), which is outside the approved worktree layout. No registered repo '
                             'can fall back to it, so nothing is placed there. '+UNSETTABLE)
                continue
            lines.append('WORKSPACE ROOT OUTSIDE LAYOUT: profile '+wr['profile']+' uses '+wr['path']
                         +', which is outside the approved worktree layout. Give the repo an explicit worktree base '
                         'under '+str(HOME/'worktrees')+' with `orca project setup-update --worktree-base-path`; '
                         'use the registered workspace convention.')
        d['maintenance']=maintenance_hold()
        lines.append(d['maintenance']['line'])
        if a.json:print(json.dumps(d,indent=2))
        else:echo('\n'.join(lines+[d['scope']]))
        return 2 if d['errors'] else (1 if not d['inspected'] else 0)
    if a.action=='repos':return repos(a.apply,a.json)
    if a.action=='skills':
        if os.geteuid()==0:raise ValueError('Install skills as j3w1, not root.')
        cmd=['orca-ide','skills','install','--skill','orca-cli','--skill','orchestration']
        if not a.apply:cmd+=['--dry-run']
        return run(cmd,check=False,timeout=None).returncode
    if a.action=='reconcile':
        if a.apply:
            import ce_stage_d
            ce_stage_d.assert_no_hold('host.orca.reconcile')
            with management():
                lifecycle_guard()
                reconcile(True)
        else:reconcile(False)
        return 0
    if a.action=='stage':
        if not a.apply:
            echo('PLAN ONLY: stage writes the new Orca unit/drop-ins and verifies the loaded configuration.')
            echo('It does NOT restart Orca: running terminals and agents are untouched. Repeat with apply at the end.');return 0
        import ce_stage_d
        ce_stage_d.assert_no_hold('host.orca.stage')
        with management():stage()
        return 0
    if a.action=='pair' and a.kind!='mobile':
        ready=latest_ready();p=ready.get('pairing',{})
        if not p.get('available'):raise ValueError('Pairing is not available in this invocation.')
        if p.get('scope')!='runtime':raise ValueError('Service is in mobile pairing mode. Use omctl host orca pair-complete apply first.')
        echo(f'Your registered workstation: Settings → Remote Orca Servers → Add Server → {DEV_HOST}\n'+p['url']);return 0
    if a.action=='resume-owed':
        if not a.apply:echo('PLAN ONLY: resume-owed brings back the seats that are not back: the Director, the leads, then '
                            'Analysts and coordinators. It closes only the proved dead old tab of the seat it starts, '
                            'settles sealed maintenance windows and their manifests, and reports BACK/FRESH/HELD. '
                            'Captured seats stay held for manual recovery until verified. Repeat with apply at the end.');return 0
        require_host(DEV_HOST)
        import ce_stage_d
        ce_stage_d.assert_no_hold('host.orca.resume-owed')
        import ce_orca_restart
        import ce_orca_resume
        import ce_orca_window
        settled = []
        boot_result = {}
        recovery_lock = management
        if os.geteuid() == 0 and os.environ.get('CE_DETACHED_RELEASE') == '1':
            from ce_release_jobs import management_lock
            recovery_lock = management_lock
        try:
            with recovery_lock():
                ce_stage_d.assert_no_hold('host.orca.resume-owed')
                ce_orca_window.ready_owed()
                start = ce_orca_window._service().get('InvocationID')
                boot_result = ce_orca_resume.resume_boot_owed(
                    start=start, retry=True, use_management_lock=False, boundary='host.orca.resume-owed')
                ce_orca_restart.record_pass(start, boot_result)
                left, held = ce_orca_resume.settlement(settle=True, settled=settled)  # one snapshot: settles superseded absent manifests, verifies companions, reads holds
        finally:
            for item in settled:
                echo('Settled closed Orca window '+item['id']+' (superseded by '+item['superseded_by']+'; record: '+item['path']+').')
        left = list(left)
        if boot_result.get('report'):
            echo(boot_result['report'])
        if boot_result.get('status') == 'deferred':
            left.append((f"boot_recovery ({boot_result.get('reason') or 'deferred'})",
                         'sudo omctl host orca resume-owed apply'))
        for row in boot_result.get('owed') or ():
            name = 'Director' if row.get('role') == 'director' else f"Lead {row.get('project')}"
            left.append((f"{name} ({row.get('code') or 'owed'})", row.get('command') or 'sudo omctl host orca resume-owed apply'))
        if boot_result.get('status') == 'fenced':
            echo('NOT RESUMED: boot bring-back is fenced (' + str(boot_result.get('reason') or 'fenced') + ').')
            return 1
        manual_guidance = ('docs/agents/ROLES.md#orca-restart-and-reboot-recovery; '
                           'sudo omctl tasks roles director bring-back apply --json or '
                           'sudo omctl tasks roles lead PROJECT bring-back apply --json')
        if left:
            echo('NOT RESUMED: '+str(len(left))+' role sessions are not settled:\n'
                 +'\n'.join('  '+title+': '+command for title,command in left)
                 +'\nRead sudo ls '+str(ce_orca_resume.root_folder())+', then run sudo omctl host orca resume-owed apply again.')
            if held:
                echo('MANUAL RECOVERY: '+str(len(held))+' captured entries remain held for manual recovery (not owed):\n'
                     +'\n'.join('  '+title+': '+path for title,path in held)
                     +'\nThese entries start nothing. Most seats come back by themselves; a role the seat report still names: '+manual_guidance+'.')
            return 1
        if held:
            echo('No automated session settlement is owed; '+str(len(held))+' captured entries remain held for manual recovery:\n'
                 +'\n'.join('  '+title+': '+path for title,path in held)
                 +'\nThese entries start nothing. Most seats come back by themselves; a role the seat report still names: '+manual_guidance+'.')
            return 0
        echo('No automated session settlement is owed; no captured entries remain held for manual recovery.');return 0
    if a.action=='activate' and not pending():
        echo('Nothing staged: no pending Orca policy activation. The service was not touched.');return 0
    if not a.apply:
        echo('PLAN ONLY: '+a.action+'. Repeat with apply at the end. Once running under KillMode=process, Orca stop/restart keeps live agents running; under the old KillMode (mixed), it ends live terminals and agents.');return 0
    require_host(DEV_HOST)
    if a.action in ('stop','restart','activate','pair','pair-complete'):owner_admin()
    import ce_stage_d
    ce_stage_d.assert_no_hold('host.orca.' + a.action)
    import ce_orca_window
    with management():
        lifecycle_guard()
        drained=None
        if a.action in ('stop','restart','activate','pair','pair-complete') and capture(['systemctl','is-active',ORCA_UNIT])[0]==0:
            confirm('Confirm DRAINED to stop Orca (under KillMode=process live agents keep running; under the old KillMode (mixed) live jobs and terminals end). Paired client storage is retained.','DRAINED')
            # The owner's authorization of a session-ending step: recorded as an Orca window at the stop.
            drained=ce_orca_window.owner_drained('host orca '+a.action+' apply')
        if a.action=='start' and ce_orca_window.service_state()[0]=='up':
            echo('Orca is already running; nothing changed.')
            return 0
        if a.action=='stop':
            ce_stage_d.assert_no_hold('host.orca.stop')
            ce_orca_window.unit('stop', runner=run, window=lambda: ce_orca_window.step(
                drained,'stop',ce_orca_window.command_id(),'host.orca.stop'))
            import ce_orca_resume
            ce_orca_resume.hold_owed('owner_stopped')
            return 0
        if a.action in ('pair','pair-complete'):
            ce_stage_d.assert_no_hold('host.orca.' + a.action)
            runtime=pathlib.Path('/run/systemd/system/orca-serve.service.d/90-ce-pairing.conf')
            if a.action=='pair':atomic(runtime,'[Service]\nEnvironment=CE_ORCA_MOBILE_PAIRING=1\n')
            else:runtime.unlink(missing_ok=True)
            run(['systemctl','daemon-reload'])
        window=lambda: ce_orca_window.step(drained,'restart',ce_orca_window.command_id(),'host.orca.'+a.action)
        ready=activate_now(a.action,window=window)
        if a.action=='start':ce_orca_window.settle_start(ready.get('runtimeId'))
        if a.action=='pair':
            p=ready.get('pairing',{})
            if p.get('scope')!='mobile' or not p.get('available'):raise ValueError('Mobile offer missing.')
            echo('phone: Tailscale ON → Orca Mobile → Pair → paste this link\n'+p['url'])
            echo('After pairing: sudo omctl host orca pair-complete apply (ends any newly started sessions).')
        else:
            echo('Current invocation is ready at '+ready.get('advertisedEndpoint','unknown')+'. Pair via omctl host orca pair desktop.')
    return 0
