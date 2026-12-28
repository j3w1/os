"""Read-only execution context: evidence, not an inference from a shell prompt."""
from __future__ import annotations
import argparse, json, os, pathlib, re, socket, subprocess

ORCA_OWNER = 'ORCA TRUSTED OWNER'
ORCA_CONFINED = 'ORCA CONFINED — ACTIVATION PENDING'

def classify(cgroup, nnp, uid):
    if re.search(r'^(?:0::)?/om\.slice/om-workloads\.slice/om-admin-[^/]+\.service(?:/|$)', cgroup):
        # Deliberately unconfined: full owner privilege, never labelled as a sandbox. Anchored where
        # systemd starts these units (om_agent.unit_argv), so no nested cgroup can borrow the name.
        return 'CE ADMIN AGENT — FULL OWNER PRIVILEGE' if nnp==0 else 'CE ADMIN AGENT — BROKEN (NNP set; sudo cannot work)'
    # The OM Browser units, anchored the same way: the controller (the only peer the vault broker fills logins
    # for) and the browser with its children. Both are confined; nothing nested elsewhere can borrow the names.
    browser=re.search(r'^(?:0::)?/om\.slice/om-browser\.slice/(om-browser-controller|om-browser)\.service(?:/|$)', cgroup)
    if browser:
        label='CE BROWSER CONTROLLER' if browser.group(1)=='om-browser-controller' else 'CE BROWSER'
        return label if nnp==1 else label+' — ISOLATION MISMATCH'
    if re.search(r'/om-agent-[^/]+\.service(?:/|$)', cgroup):
        return 'CE CODING SANDBOX' if nnp==1 else 'CE WORKER — ISOLATION MISMATCH'
    if re.search(r'^(?:0::)?/om\.slice/om-workloads\.slice/orca-serve\.service(?:/|$)', cgroup):
        return ORCA_OWNER if nnp==0 else ORCA_CONFINED
    hermes=re.search(r'/(om-hermes(?:-(chat|task|build|probe|snap|observe)-[a-f0-9]{12}|-(investigate)-[0-9a-f]{8})?|om-hermes-broker@[^/]*)\.service(?:/|$)',cgroup)
    if hermes:
        # The broker is root with one capability and no NNP-free child; everything else is confined.
        if hermes.group(1).startswith('om-hermes-broker@'):return 'OM Hermes BROKER — ROOT, FIXED ACTIONS'
        kind=hermes.group(2) or hermes.group(3)
        label={None:'OM Hermes SERVICE','chat':'OM Hermes CHAT','investigate':'OM Hermes INVESTIGATION','task':'OM Hermes TASK SANDBOX','build':'OM Hermes BUILD',
               'probe':'OM Hermes PROBE','snap':'OM Hermes SNAPSHOT','observe':'OM Hermes OBSERVATION'}[kind]
        return label if nnp==1 else label+' — ISOLATION MISMATCH'
    gov=re.search(r'/(om-gov[xr]-[0-9a-f]{12}-[0-9]+|om-govf-[0-9a-f]{12}(?:-[0-9a-f]{16})?|om-gov-(?:admission|credential)@[^/]*|om-owner-requests@[^/]*|om-gov-reconcile|om-telegram-relay|om-monitor)\.service(?:/|$)',cgroup)
    if gov:
        # The governed administrator (#62): confined executors and relay, root services with fixed jobs.
        name=gov.group(1)
        if name.startswith('om-govx-'):return 'CE GOVERNED EXECUTOR' if nnp==1 else 'CE GOVERNED EXECUTOR — ISOLATION MISMATCH'
        if name.startswith('om-govf-'):
            return 'CE GOVERNED FRONT — ROOT, ONE REQUESTED CHANGE' if nnp==1 else 'CE GOVERNED FRONT — ISOLATION MISMATCH'
        if name.startswith('om-govr-'):
            return 'CE GOVERNED ROOT STEP — ROOT, ONE REQUESTED STEP' if nnp==1 else 'CE GOVERNED ROOT STEP — ISOLATION MISMATCH'
        if name=='om-telegram-relay':return 'CE TELEGRAM RELAY' if nnp==1 else 'CE TELEGRAM RELAY — ISOLATION MISMATCH'
        return {'om-gov-reconcile':'CE ADMIN RECONCILE — ROOT','om-monitor':'CE MONITOR — ROOT, DETERMINISTIC'}.get(
            name,'CE ADMIN ADMISSION — ROOT, GOVERNED' if name.startswith(('om-gov-admission@', 'om-owner-requests@')) else 'CE CREDENTIAL SERVICE — ROOT, NO NETWORK')
    if nnp==1: return 'RESTRICTED / UNCLASSIFIED'
    if uid==0 and nnp==0: return 'ROOT ADMIN SESSION'
    if nnp==0 and re.search(r'/session-[^/]+\.scope',cgroup): return 'ORDINARY LOGIN SESSION — PRIVILEGES NOT TESTED'
    return 'UNCLASSIFIED SESSION'


_UNSET = object()


def _validated_home(home=_UNSET) -> str:
    import om_core
    import om_settings
    raw = om_core.HOME if home is _UNSET else home
    home_str = str(raw) if raw is not None else ''
    err = om_settings._check_value(om_settings._BY_SECTION['']['home'], home_str)
    if err:
        raise ValueError(err)
    return home_str.rstrip('/')


def inspect(pid=None, proc_root=pathlib.Path('/proc')):
    pid=pid or os.getppid(); p=proc_root/str(pid)
    result={'pid':pid,'host':socket.gethostname(),'mode':'UNKNOWN','full_sandbox_certified':False}
    try:
        data=dict(line.split(':',1) for line in (p/'status').read_text().splitlines() if ':' in line)
        nnp=int(data.get('NoNewPrivs','-1')); uid=int(data['Uid'].split()[1])
        cg=(p/'cgroup').read_text().strip()
        result.update(euid=uid,no_new_privileges=nnp,cgroup=cg,mode=classify(cg,nnp,uid),
                      seccomp=data.get('Seccomp','unknown').strip(),name=data['Name'].strip())
        try: result['cwd']=os.readlink(p/'cwd')
        except OSError: result['cwd']='unavailable'
        result['mount_namespace']=os.readlink(p/'ns/mnt')
        from om_core import HOME, OWNER
        home_str = _validated_home(HOME)
        mounts=[]
        for line in (p/'mountinfo').read_text().splitlines():
            f=line.split()
            if len(f)<6: continue
            path=f[4].replace('\\040',' ')
            if path in ('/','/root','/run/user','/run/dbus','/home',home_str,home_str+'/.ssh',home_str+'/.local/bin','/home/om-hermes') or path.startswith((home_str+'/dev/',home_str+'/worktrees/','/home/om-hermes/',home_str+'/.cache/om/tasks/')):
                mounts.append({'path':path,'options':f[5]})
        result['mounts']=mounts
        result['local_privilege_note']=('Privilege escalation disabled by NNP' if nnp==1 else
                                        'Orca trusted-owner execution: owner sudo and real HOME; authorization has NOT been probed'
                                        if result['mode']==ORCA_OWNER else
                                        f'CE ADMIN AGENT: {OWNER} NOPASSWD sudo is available in this unit by design'
                                        if 'CE ADMIN AGENT' in result['mode'] else
                                        'NNP not set; sudo authorization has NOT been tested')
        result['cloud_note']='Cloud API authority is independent of local sudo; approved coding agents may use configured account keys.'
        if result['mode'] in (ORCA_OWNER,ORCA_CONFINED):
            result['exit_hint']=('Run exit or press Ctrl+D to close this Orca terminal shell; this does not return to an owner SSH session. '
                                 +('A fresh Orca terminal remains confined until the service policy is activated.'
                                   if result['mode']==ORCA_CONFINED else
                                   'A fresh Orca terminal uses trusted-owner execution.'))
        else:
            result['exit_hint']='Run exit or press Ctrl+D to return to the outer shell. This does not remove restrictions in-place.' if nnp==1 else 'No nested OS sandbox established; exit may close this SSH session.'
    except (OSError,ValueError,KeyError) as e:
        result['error']=type(e).__name__+': '+str(e)
    return result


def main(argv=None):
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--json',action='store_true');ap.add_argument('--pid',type=int)
    ap.add_argument('--check-sudo',action='store_true',help='Explicitly probe this invoking user with bounded sudo -n true; no persistent system change.')
    a=ap.parse_args(argv)
    if a.pid is not None and a.pid<=0: ap.error('PID must be positive.')
    d=inspect(a.pid)
    if a.check_sudo:
        if a.pid is not None:ap.error('--check-sudo cannot assess another PID; omit --pid.')
        if d.get('no_new_privileges')==1:d['sudo_probe']='NOT RUN: NoNewPrivileges already blocks elevation'
        else:
            try:
                r=subprocess.run(['sudo','-n','true'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=5)
                d['sudo_probe']='AVAILABLE (sudo -n true succeeded)' if r.returncode==0 else 'UNAVAILABLE (not proof of a sandbox)'
            except (OSError,subprocess.TimeoutExpired):d['sudo_probe']='NOT VERIFIED (missing tool or timeout)'
    if a.json: print(json.dumps(d,indent=2))
    else:
        print('\nOS CONTEXT — '+d['mode'])
        for k in ('host','pid','euid','cwd','cgroup','mount_namespace','no_new_privileges'):
            print(f'{k.replace("_"," "):22} {d.get(k,"unavailable")}')
        for m in d.get('mounts',[]): print(f'  {m["options"]:20} {m["path"]}')
        for k in ('local_privilege_note','sudo_probe','cloud_note','exit_hint','error'):
            if k in d: print('\n'+d[k])
        print('\nRead-only observation; use omctl agents test PROJECT apply for a live standalone boundary test.\n')
    return 2 if 'error' in d or 'MISMATCH' in d['mode'] else 0
