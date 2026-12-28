"""Controlled coding workers and the explicit CE ADMIN AGENT mode.

run   — restricted worker: NNP=1, single-project writes, no sudo.
admin — owner privilege (j3w1 NOPASSWD: ALL), unconfined, labelled and audited.

The acceptance fingerprint has one implementation, `source_hashes(base=INSTALLED)`,
which the doctor imports, so the writer and the reader hash the same files.
`launch(test_mode=True)` refuses to run from a checkout: recording installed hashes
for code that did not run would certify the wrong bytes. Any change to a
fingerprinted file invalidates the record, and the doctor reports NOT_TESTED until
`omctl agents test PROJECT apply` is run again.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import pathlib
import pwd
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

import om_context
from om_core import (DEV_HOST, CONFIG, HOME, INSTALLED, OWNER, REPO, REPORTS, VAR, boot_id,
                     capture, config, env_values, iso_now, name, require_host, run, sandbox_props)
from om_policy import admin_props

# Root-owned and deliberately outside every entry in writable_profiles. The reports
# directory is writable to confined workers, so a record kept there could be authored
# by the very sandbox it certifies. Writing this costs one noninteractive sudo.
ACCEPTANCE = VAR / 'standalone-agent-boundary.json'
ADMIN_SESSIONS = REPORTS / 'admin-agent-sessions.jsonl'
EXPECTED_TEST_CHECKS = ('unprivileged', 'no_new_privileges', 'project-write',
                        'home-write-blocked', 'owner-bin-write-blocked', 'ssh-hidden')
UNIT_NAME = re.compile(r'om-(?:agent|admin)-[a-f0-9]{12}(?:\.service)?\Z')
TOOLS = ('claude', 'codex', 'junie', 'agy', 'bash')


def admin_audit(event,**fields):
    """Operational session record. The systemd journal is the system-side record;
    an admin agent runs with owner privilege and could edit this file, so it is
    evidence of intent and sequence, not a tamper-proof control.

    Coding workers can write the reports folder, and this runs unconfined (#62 X-3). So the log
    is opened without following a symlink at either level and without blocking on a FIFO, and it
    must be a regular file of the caller's with one link; a planted link can never make the
    owner append to ~/.zshrc. Strings lose control characters, `$` and backticks, so a row
    carries no shell expansion even where it lands.

    An unsafe log is not written, and the session goes on: the record is evidence, and a missing
    one must never stop the session it describes (an exceptional session's grant is already
    spent). The record goes to stderr instead, with `log_refused` saying why; for a unit that is
    its journal, which no worker can edit, and for `agents admin` the owner's terminal."""
    import errno,stat,unicodedata
    def clean(value):
        if isinstance(value,str):
            return ''.join(ch for ch in value if ch not in '$`' and unicodedata.category(ch) not in ('Cc','Cf','Zl','Zp'))
        if isinstance(value,dict): return {clean(k):clean(v) for k,v in value.items()}
        if isinstance(value,(list,tuple)): return [clean(v) for v in value]
        return value
    entry=clean({'schema_version':1,'event':event,'ts':iso_now().isoformat(),
                 'boot_id':boot_id(),**fields})
    try:
        ADMIN_SESSIONS.parent.mkdir(parents=True,exist_ok=True)
        folder=os.open(ADMIN_SESSIONS.parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW|os.O_CLOEXEC)
        try:fd=os.open(ADMIN_SESSIONS.name,os.O_WRONLY|os.O_APPEND|os.O_CREAT|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC,0o600,dir_fd=folder)
        finally:os.close(folder)
        try:
            info=os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_nlink!=1:
                raise OSError(errno.EPERM,'not a regular file of uid '+str(os.geteuid())+' with one link')
            os.fchmod(fd,0o600)
            data=memoryview((json.dumps(entry)+'\n').encode())
            while data:data=data[os.write(fd,data):]
        finally:os.close(fd)
    except OSError as e:
        entry['log_refused']=clean(str(ADMIN_SESSIONS)+': '+errno.errorcode.get(e.errno,'error')+' ('+str(e.strerror)+')')
        print(json.dumps({'om_admin_session_record':entry}),file=sys.stderr,flush=True)
    return entry

def project_snapshot():
    """Compact structural state for an ADMIN session record, never a refusal.

    An admin agent can move anything the owner can and no CLI guard sees it, so
    the session records the contract before and after and names what it broke.
    A session may be started precisely to repair a bad layout, so pre-existing
    findings are recorded, not held against the launch."""
    try:
        import om_project_contract as contract
        return contract.baseline(contract.inspect())
    except Exception as e:
        return {'summary': 'NOT_TESTED: ' + type(e).__name__, 'violations': []}


def source_hashes(base: pathlib.Path = INSTALLED) -> dict:
    """Every input that decides a standalone worker's write authority.

    config.json supplies writable_profiles, which agent_paths() turns into
    ReadWritePaths verbatim; om_core composes those properties and validates the
    config; om_context gates launching from an already-restricted context. Hashing
    only the launcher and the policy module let a config edit widen later workers
    while an earlier PASS stayed trusted for the rest of the boot.

    One function, used by both the writer and the doctor, so the two key sets
    cannot drift and silently invalidate every record. `base` exists for tests.
    """
    paths = {
        'om_agent.py': base / 'lib/om_agent.py',
        'om-sandbox-probe': base / 'bin/om-sandbox-probe',
        'om_policy.py': base / 'lib/om_policy.py',
        'om_owner_pts.py': base / 'lib/om_owner_pts.py',
        'om-owner-pts': base / 'bin/om-owner-pts',
        'om_core.py': base / 'lib/om_core.py',
        'om_settings.py': base / 'lib/om_settings.py',
        'om_context.py': base / 'lib/om_context.py',
        'config.json': CONFIG,
    }
    return {k: hashlib.sha256(v.read_bytes()).hexdigest() for k, v in paths.items()}


def acceptance_write(text=None):
    """Create or remove the root-owned acceptance record.

    j3w1 holds NOPASSWD sudo, so this needs no new authority; a confined worker has
    none, which is the point. Returns False when sudo is unavailable rather than
    falling back to a worker-writable location."""
    if text is None:
        return subprocess.run(['sudo','-n','rm','-f','--',str(ACCEPTANCE)],capture_output=True).returncode==0
    if subprocess.run(['sudo','-n','true'],capture_output=True).returncode!=0:return False
    tmp=pathlib.Path(tempfile.mkdtemp(prefix='om-acceptance-'))/'record.json'
    try:
        tmp.write_text(text)
        subprocess.run(['sudo','-n','install','-d','-m','0755','-o','root','-g','root',str(ACCEPTANCE.parent)],check=True,capture_output=True)
        subprocess.run(['sudo','-n','install','-m','0644','-o','root','-g','root',str(tmp),str(ACCEPTANCE)],check=True,capture_output=True)
        return True
    except subprocess.CalledProcessError:
        return False
    finally:
        shutil.rmtree(tmp.parent,ignore_errors=True)


def record_test_acceptance(repo,report):
    checks=report.get('checks') if isinstance(report,dict) else None
    valid=(report.get('passed') is True and isinstance(checks,dict) and all(checks.get(k) is True for k in EXPECTED_TEST_CHECKS))
    if not valid:
        acceptance_write(None)
        raise ValueError('Sandbox probe did not return the complete expected PASS set; prior acceptance record removed.')
    data={
        'schema_version':1,
        'generated_at':iso_now().isoformat(),
        'boot_id':boot_id(),
        'repo':repo,
        'scope':'standalone worker only',
        'passed':True,
        'checks':{k:True for k in EXPECTED_TEST_CHECKS},
        'source_sha256':source_hashes(),
    }
    if acceptance_write(json.dumps(data,indent=2)+'\n'):
        print('Recorded current-boot standalone boundary acceptance: '+str(ACCEPTANCE))
    else:
        print('Probe PASSED, but no acceptance record was written: '+str(ACCEPTANCE)
              +' is root-owned and noninteractive sudo is unavailable here.')
        print('Rerun omctl agents test PROJECT apply in an owner shell; the doctor will keep reporting NOT_TESTED until then.')


def unit_argv(unit,tool,r,cwd,*,admin,options,cfg=None,props=(),env=None):
    """systemd-run for a coding worker or a CE ADMIN AGENT, without sudo and without the command.

    One builder, so OM Hermes's owner.exec run, which root admission starts, is the unit
    `agents admin` starts: the same label, slice, properties and environment markers.
    `r` is None for a session that belongs to no project."""
    where=f' {tool} in {r}' if r else f' {tool}'
    args=['systemd-run','--quiet','--collect',*options,'--unit='+unit,'--uid='+OWNER,'--gid='+OWNER,
          '--slice=om-workloads.slice','--working-directory='+str(cwd),
          '--description='+('CE ADMIN AGENT' if admin else 'OS coding worker')+where]
    # Admin units are deliberately unconfined; workers always carry the invariants.
    from om_owner_pts import resolve_properties
    policy = (admin_props() if admin else sandbox_props(cfg,r)+['KillMode=control-group','TimeoutStopSec=30'])+list(props)
    for prop in resolve_properties(policy, unit):
        args+=['--property='+prop]
    values=env_values()
    if r: values['OM_AGENT_REPO']=r
    values.update(OM_AGENT_UNIT=unit,OM_CONTEXT='admin' if admin else 'coding')
    if admin: values['OM_ADMIN_AGENT']='1'
    values.update(env or {})
    if not admin:
        import om_send_guard
        values = om_send_guard.seat_env(values, wrapper_dir=INSTALLED / 'orca-terminal',
                                        bash_env=INSTALLED / 'templates' / 'orca-bash-env.sh')
    for k,v in values.items(): args+=['--setenv='+k+'='+v]
    return args


def _linux_user() -> str:
    import om_settings

    return str(om_settings.core_snapshot()['linux_user']).strip()


def launch(repo,tool,arguments,test_mode=False,admin=False):
    if test_mode and not pathlib.Path(__file__).resolve().is_relative_to(INSTALLED):
        raise ValueError('Run the boundary test from the installed tree, not a checkout: the '
                         'record would carry installed hashes for code that did not run.')
    require_host(DEV_HOST,root=False)
    if os.geteuid()==0: raise ValueError(f'Run omctl agents run as {_linux_user()} from an owner SSH session, not as root.')
    if pwd.getpwuid(os.getuid()).pw_name!=OWNER: raise ValueError('Expected '+OWNER+'.')
    own=om_context.inspect(os.getpid())
    if own.get('no_new_privileges')!=0:
        # The same gate for both modes: a restricted context can never launch an
        # unrestricted one. sudo -n would also fail here, so this is defence in depth.
        raise ValueError('Already restricted. Use omctl agents status; exit to the outer owner SSH shell before launching another worker.')
    if admin and capture(['sudo','-n','true'])[0]!=0:
        raise ValueError(f'Admin mode requires working noninteractive sudo for {_linux_user()} in this shell; none available. Nothing was launched.')
    c=config(); r=name(repo,REPO)
    if r not in c['repos']:
        matches=difflib.get_close_matches(r,c['repos'],n=3,cutoff=.65)
        raise ValueError('Repository not registered.'+(' Did you mean '+', '.join(matches)+'?' if matches else ''))
    if tool not in TOOLS: raise ValueError('Approved tools: '+', '.join(TOOLS)+'.')
    root=HOME/'dev'/r; wt=HOME/'worktrees'/r
    if root.is_symlink() or wt.is_symlink() or not root.is_dir(): raise ValueError('Unsafe/missing workspace root.')
    cwd=pathlib.Path.cwd().resolve()
    if not cwd.is_relative_to(root) and not cwd.is_relative_to(wt): cwd=root
    executable=shutil.which(tool,path=env_values()['PATH'])
    if not executable: raise ValueError('Tool not installed: '+tool)
    unit=('om-admin-' if admin else 'om-agent-')+uuid.uuid4().hex[:12]
    env={}
    # Clear the shared history path and make interactive mode unmistakable.
    if tool=='bash': env.update(PS1=(f'[OS ADMIN {r} \\w]# ' if admin else f'[OS SANDBOX {r} \\w]$ '),HISTFILE='/dev/null')
    for k in ('TERM','COLORTERM','LANG'):
        if os.environ.get(k): env[k]=os.environ[k]
    args=['sudo','-n']+unit_argv(unit,tool,r,cwd,admin=admin,cfg=c,options=('--wait','--pipe' if test_mode else '--pty'),env=env)
    if test_mode:
        args+=['--','/usr/bin/python',str(INSTALLED/'bin/om-sandbox-probe')]
    else:
        args+=['--',executable]+(['--noprofile','--norc'] if tool=='bash' else [])+arguments
    if test_mode:
        result=run(args,check=False,timeout=90,stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
        output=(result.stdout or '').strip()
        if output:print(output)
        if result.returncode!=0:
            ACCEPTANCE.unlink(missing_ok=True)
            return result.returncode
        try:report=json.loads(output)
        except json.JSONDecodeError:
            ACCEPTANCE.unlink(missing_ok=True)
            raise ValueError('Sandbox probe output was not valid JSON; prior acceptance record removed.')
        record_test_acceptance(r,report)
        return 0
    if not admin:
        print(f'Entering OS coding sandbox for {r}. No sudo/SSH keys; configured cloud APIs remain available.\nUse exit/Ctrl+D to return to your owner shell.',flush=True)
        try:result=run(args,check=False,timeout=None)
        except KeyboardInterrupt:
            capture(['sudo','-n','systemctl','stop',unit+'.service'],timeout=40)
            raise
        print('Returned to outer shell. Run omctl agents status to inspect it.')
        return result.returncode
    print('='*72+f'\nCE ADMIN AGENT — {tool} in {r}\n'
          f"This session inherits {_linux_user()}'s NOPASSWD: ALL. It is NOT a sandbox: no NNP,\n"
          'no filesystem protection, SSH keys readable, host policy writable.\n'
          f'unit {unit}.service   cwd {cwd}\n'
          f'Session recorded in {ADMIN_SESSIONS}. Use exit/Ctrl+D to end it.\n'+'='*72,flush=True)
    started=time.monotonic()
    baseline=project_snapshot()
    if baseline['violations']:
        print('Workspace baseline: '+str(len(baseline['violations']))+' pre-existing finding(s). This ADMIN session starts '
              'with existing layout drift; new findings introduced by this session are recorded separately.',flush=True)
    admin_audit('start',unit=unit,repo=r,tool=tool,arguments=arguments,cwd=str(cwd),
                launcher_pid=os.getpid(),uid=os.getuid(),workspace_baseline=baseline)
    code=None
    try:
        try:result=run(args,check=False,timeout=None)
        except KeyboardInterrupt:
            capture(['sudo','-n','systemctl','stop',unit+'.service'],timeout=40)
            code=130;raise
        code=result.returncode
        return code
    finally:
        postflight=project_snapshot()
        import om_project_contract as contract
        new=contract.new_violations(baseline,postflight)
        admin_audit('end',unit=unit,repo=r,tool=tool,exit_code=code,
                    duration_s=round(time.monotonic()-started,3),
                    workspace_postflight=postflight,workspace_new_violations=new)
        if new:
            # Recorded, never repaired: moving things to silence a checker is the fault.
            print('ADMIN SESSION: LAYOUT DRIFT\nNew violations:\n'+'\n'.join('  '+v[0]+' '+v[1] for v in new))
        print(f'CE ADMIN AGENT ended: {unit}.service (exit {code}). Returned to your owner shell.')

def main(argv=None) -> int:
    """`omctl agents VERB ...`, as the command registry hands it over: the verb first."""
    a = list(sys.argv[1:] if argv is None else argv)
    verb = a[0] if a else ''
    if verb == 'list':
        return run(['systemctl', 'list-units', '--all', '--no-pager', '--plain',
                    'om-agent-*.service', 'om-admin-*.service'], check=False).returncode
    if verb == 'sessions':
        # Workers can write the reports folder: read it as admin_audit writes it (no link, no FIFO,
        # a regular file only) and print no control character a worker put there (#62 X-3).
        import stat,unicodedata
        try:fd=os.open(ADMIN_SESSIONS,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC)
        except FileNotFoundError:
            print('No admin agent sessions recorded.')
            return 0
        with os.fdopen(fd,'rb') as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise ValueError(str(ADMIN_SESSIONS)+' is not a regular file; nothing was read. Check it before trusting it.')
            text=f.read().decode(errors='replace')
        print(''.join(ch for ch in text if ch=='\n' or unicodedata.category(ch) not in ('Cc','Cf','Zl','Zp')),end='')
        return 0
    if verb == 'stop':
        if len(a) != 3 or a[2] != 'apply' or not UNIT_NAME.fullmatch(a[1]):
            raise ValueError('Use omctl agents stop om-agent-<12 hex characters>.service '
                             'apply (or om-admin-...); this ends that worker.')
        return run(['sudo', '-n', 'systemctl', 'stop', a[1]], check=False).returncode
    if verb == 'test' and len(a) == 2:
        return launch(a[1], 'bash', [], True)
    if verb == 'run':
        if len(a) < 3:
            raise ValueError('Expected PROJECT AGENT_TOOL; see omctl help agents run.')
        return launch(a[1], a[2], a[3:])
    raise ValueError('Unknown agents verb: ' + (verb or '(none)') + '; see omctl help agents.')
