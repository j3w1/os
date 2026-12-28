"""Full machine health report.

The workspace rows come from an in-process ce_projects.audit(), never from a
command resolved through $PATH, and the acceptance fingerprint is imported from
ce_agent rather than reimplemented here, so the writer and the reader cannot drift.

A check the calling context cannot inspect is NOT_TESTED, never PASS and never
FAIL: a refused probe proves nothing about the machine either way.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import re
import shutil
import socket

import ce_projects
from ce_agent import ACCEPTANCE, EXPECTED_TEST_CHECKS, source_hashes
from ce_core import (DEV_HOST, DEV_VCPU, CLAUDE_TMP_BASE, edge_summary, edge_call, EDGE_SSH,
                     edge_ssh_unavailable_for_root, gateway_configured, ORCA_ROOT, HOME, LOCAL_REG, as_owner, boot_id, REPO, capture, inspectable,
                     iso_now, name, local_time, records, utc_parse)
from ce_firewall import table as firewall_table, violations as firewall_violations
from ce_tailnet import INGRESS
from ce_orca import workspace_roots as orca_workspace_roots, workspace_verdict as orca_workspace_verdict
from ce_policy import sshd_violations, unit_properties


CLAUDE_SCRATCH_WARN_GIB = 20


def claude_scratch_bytes(base):
    """Disk use of the Claude scratch base; what cannot be read or vanishes meanwhile counts as nothing."""
    total = 0
    for folder, _, files in os.walk(base):
        for name in files:
            try:
                total += os.lstat(os.path.join(folder, name)).st_blocks * 512
            except OSError:
                continue
    return total


def orca_pin():
    """Reviewed Orca release from the kit's own toolchain pin, or None if unreadable.
    Read beside this script so the check works from a checkout and from the install."""
    from ce_toolchain import pins
    try:
        doc = pins(pathlib.Path(__file__).resolve().parents[1])
    except (OSError, ValueError):
        return None
    pin = doc.get('orca') if isinstance(doc, dict) else None
    if isinstance(pin, str) and pin:
        return pin if pin.startswith('v') else 'v' + pin
    return None

def owner(argv):
    """An owner probe: as j3w1 under sudo, from the owner's home, whatever the caller's directory,
    with a root-owned PATH: the owner's own begins with directories sandboxed workers can write."""
    from ce_toolchain import ROOT_PATH
    return as_owner(['/usr/bin/env', '-C', str(HOME), 'PATH=' + ROOT_PATH, *argv])


def auth_rows():
    import ce_auth_registry as auth
    levels = {auth.AUTHENTICATED: 'PASS', auth.NOT_TESTED: 'NOT_TESTED', auth.NA: 'NOT_TESTED'}
    return [(levels.get(r['state'], 'WARN'), 'auth:' + r['id'], r['state'] + ': ' + r['detail'])
            for r in auth.check()['providers']]


def edge_rows():
    """Gateway health rows for `omctl host check --edge`."""
    if not gateway_configured():
        return [('INFO', 'edge:reachable', 'not configured')]
    reason = edge_ssh_unavailable_for_root('omctl host check --edge')
    if reason:
        return [('NOT_TESTED', 'edge:reachable', reason)]
    try:
        summary = edge_summary(lambda op, params: edge_call(op, params, argv=owner(EDGE_SSH)))
    except (OSError, ValueError):
        return [('WARN', 'edge:reachable', 'the gateway did not answer')]
    return [('NOT_TESTED' if code is None else 'WARN' if code else 'PASS', 'edge:' + check,
             'unknown' if code is None else 'failed' if code else 'passed')
            for check, code in summary['checks'].items()]

def hermes_observation(cgroup=pathlib.Path('/proc/self/cgroup')):
    """An OM Hermes observation unit sees the system bus, so it runs only root-owned code."""
    try:return '/ce-hermes-observe-' in cgroup.read_text()
    except OSError:return False

TOOLS=('hostname','git','gh','node','npm','pnpm','python','php','composer','claude','codex','junie','agy','doctl','vercel','neon')
# Owner-installed tools and their ce_toolchain names; the rest are root-owned Arch packages in /usr/bin.
OWNER_TOOLS={'pnpm':'pnpm','claude':'claude','codex':'codex','junie':'junie','agy':'agy','vercel':'vercel','neon':'neonctl'}

def tool_rows(restricted):
    """(level, check, detail) per developer tool, each run by its own path, never found through
    PATH. In a restricted context (no new privileges: a sandbox or a Hermes observation) the
    owner-installed ones are read from their files instead of run: sandboxed workers can write
    where some of them live."""
    import ce_toolchain as tc
    rows=[]
    for cmd in TOOLS:
        name=OWNER_TOOLS.get(cmd)
        if cmd == 'junie':
            observed = tc.observe(name)
            state = observed['state']
            detail = ('not installed' if state == 'missing' else str(observed['value']) + ' left unchanged' if state == 'present' else 'unknown')
            rows.append(('INFO' if state != 'unknown' else 'NOT_TESTED', 'tool:junie', detail))
            continue
        if name and restricted:
            o=tc.observe(name)
            rows.append(({'present':'INFO','missing':'FAIL'}.get(o['state'],'NOT_TESTED'),'tool:'+cmd,
                         ('files show '+str(o['value'])+'; not run in this restricted context' if o['state']=='present'
                          else o['reason'])[:250]))
            continue
        exe=str(tc.LAUNCHERS[name]) if name else '/usr/bin/'+cmd
        rc,o=capture(owner([exe,'version' if cmd=='doctl' else '--version']),timeout=15)
        # A refused or timed-out probe proves nothing; an answer, or an absent program, does.
        level='PASS' if rc==0 else 'FAIL' if inspectable(rc,o) and not o.startswith('TimeoutExpired') else 'NOT_TESTED'
        rows.append((level,'tool:'+cmd,(o.splitlines()[0] if o else 'not found')[:250]))
    return rows

def install_row(kit):
    """One row for installation completeness, from the same inventory `--missing` installs: the
    declared packages and pinned tools. Setup and logins are not installation and never count here."""
    import ce_machine_update
    try:
        found=ce_machine_update.missing_components(kit,'dev')
    except (OSError,ValueError,KeyError,TypeError) as e:
        return 'NOT_TESTED','install','Not inspectable: '+type(e).__name__+': '+str(e)[:160]
    gaps=found['packages']+found['tools']+found['conflicts']
    if gaps:
        return 'FAIL','install',('Missing: '+', '.join(gaps))[:220]+'; install with sudo omctl host update apply --missing'
    if found['not_inspectable']:
        return 'NOT_TESTED','install','Not inspectable here: '+'; '.join(found['not_inspectable'])[:220]
    return 'PASS','install','Every declared package and pinned tool is installed'

def node_row(kit):
    """Compare the system Node executable with the reviewed installed major."""
    from ce_toolchain import observe, pins
    try:
        doc = pins(kit)
    except FileNotFoundError:
        return 'FAIL', 'node-major', 'Installed toolchain.json is missing (reviewed node_major unavailable)'
    except ValueError:
        return 'FAIL', 'node-major', 'Installed toolchain.json is malformed (reviewed node_major unavailable)'
    except OSError as e:
        return 'NOT_TESTED', 'node-major', 'Cannot read node_major from installed toolchain.json: ' + type(e).__name__
    reviewed = doc.get('node_major') if isinstance(doc, dict) else None
    if type(reviewed) is not int or reviewed < 1:
        return 'FAIL', 'node-major', 'Installed toolchain.json needs a positive integer node_major'
    node = observe('node')
    if node['state'] == 'present':
        level = 'PASS' if node['value'] == str(reviewed) else 'FAIL'
        return level, 'node-major', f"/usr/bin/node reports major {node['value']} (reviewed major {reviewed})"
    level = 'FAIL' if node['state'] == 'missing' else 'NOT_TESTED'
    return level, 'node-major', f"{node['reason']} (reviewed major {reviewed})"


def acceptance_owner_ok(st):
    """A boundary certificate must not be authorable by the sandbox it certifies.
    Root-owned, and not writable by group or other."""
    return st.st_uid==0 and not st.st_mode&0o022

def standalone_acceptance():
    if not ACCEPTANCE.exists():
        return 'NOT_TESTED','Run omctl agents test PROJECT apply in an owner shell; no explicit acceptance record exists for this boot/source.'
    try:
        if ACCEPTANCE.is_symlink() or not ACCEPTANCE.is_file():raise ValueError('record is not a regular file')
        if not acceptance_owner_ok(ACCEPTANCE.stat()):raise ValueError('record must be root-owned and not group/other writable')
        d=json.loads(ACCEPTANCE.read_text())
        if d.get('schema_version')!=1 or d.get('passed') is not True:raise ValueError('record is not a schema-v1 PASS')
        checks=d.get('checks')
        if not isinstance(checks,dict) or not all(checks.get(k) is True for k in EXPECTED_TEST_CHECKS):raise ValueError('record is missing an expected PASS check')
        current_boot=boot_id()
        if d.get('boot_id')!=current_boot:return 'NOT_TESTED','Last explicit agent-boundary PASS belongs to another boot; rerun omctl agents test PROJECT apply.'
        if d.get('source_sha256')!=source_hashes():return 'NOT_TESTED','Installed agent/probe/policy source changed after the last explicit PASS; rerun omctl agents test PROJECT apply.'
        when=local_time(utc_parse(str(d.get('generated_at',''))));repo=name(d.get('repo'),REPO)
        return 'PASS',f'Explicit agent-boundary test PASS for {repo} at {when}; current boot and installed source hashes match.'
    except (OSError,ValueError,KeyError,json.JSONDecodeError) as e:
        return 'NOT_TESTED','Acceptance record is not trusted: '+type(e).__name__+': '+str(e)

def privileged(argv):
    """A root-only probe: run directly as root, through sudo -n otherwise. Under NoNewPrivileges sudo refuses
    even for root (dev.host.check runs this check in a CE root unit), so root never goes through it."""
    return list(argv) if os.geteuid()==0 else ['sudo','-n',*argv]


def orca_execution_rows(st):
    """Loaded owner policy and observed running authority are separate facts."""
    if not st['inspected']:
        rows=[('NOT_TESTED','orca-owner-runtime',st['detail']+'; run in an owner shell.')]
    else:
        rows=[('FAIL' if st['errors'] else 'PASS','orca-owner-runtime',
               st['errors'] or 'Loaded trusted-owner Orca policy checked.')]
        rows += [('WARN' if note.startswith('ACTIVATION PENDING') else 'NOT_TESTED',
                  'orca-running-owner',note) for note in st.get('limitations',[])]
    return rows+[('INFO','orca-owner-scope',st['scope'])]


# ---------- reading the result: what each row means for the owner ----------

#: Rows that are the owner's decision, not a fault: reported, never counted against health.
DEFERRED=('reboot-pending','tool-pins','orca-release-pin')
#: World-readable root-written baseline: OOM kills are counted since it, not since boot.
BASELINE=pathlib.Path('/var/lib/ce-dev/host-check-baseline.json')
BASELINE_AGE=86400
OOM_MEMCG_QUIET_S=1800   # 30 minutes without a new service memory-limit OOM kill closes the warning (#1377)


def category(row):
    if row['check'] in DEFERRED and row['level']=='INFO':return 'deferred'
    return {'FAIL':'fault','WARN':'fault','DRIFT':'fault','NOT_TESTED':'coverage','PASS':'ok'}.get(row['level'],'info')


def remedy(row, root):
    """The next step for a row that needs one, from what the row is about; None rather than generic advice."""
    check,level=row['check'],row['level']
    if check=='standalone-agent-boundary':return 'omctl agents test os apply'
    if check=='reboot-pending' and level=='INFO':return 'reboot when convenient (your decision; OS never reboots on its own)'
    if check=='tool-pins' and level=='INFO':return 'your decision: omctl host update pins (in your own shell) records them'
    if check=='orca-release-pin' and level=='INFO':return 'a pin release records the installed Orca (your decision)'
    if level=='NOT_TESTED':
        if check.startswith(('tool:','auth:')):
            return 'omctl host check --auth in your own shell' if root else None
        return None if root else 'sudo omctl host check'
    if level not in ('FAIL','WARN','DRIFT'):return None
    if check=='tailscale-version':return 'restart tailscaled after a Tailscale package update'
    sudo='' if root else 'sudo '         # root is never told to use sudo
    if check=='install':return sudo+'omctl host update apply --missing'
    if check=='claude-scratch':return 'sudo systemctl start ce-root-hygiene.service; its journal names every folder kept and why'
    if check=='failed-units':return 'systemctl --failed, then journalctl -u UNIT'
    if check.startswith('space:') or check.startswith('inodes:'):return 'free space on '+check.split(':',1)[1]
    if check.startswith('hermes'):return sudo+'omctl host hermes status'
    if check=='git-in-tool-state':return 'the detail names the reason; inspect that folder (omctl projects check --deep --json lists them all)'
    if check.startswith('orca'):return sudo+'omctl host orca status'
    if check.startswith('browser-memory:'):return 'close heavy tabs in that browser\'s viewer; a restart loses unsent input'
    if check=='workload-oom-events':return 'journalctl -k --grep "Killed process" for what was killed'
    if check.startswith('auth:'):return 'omctl auth heal apply'
    if check.startswith('service:'):return 'systemctl status '+check.split(':',1)[1]
    if check.startswith('edge:'):return 'omctl net status'
    if check in ('firewall','firewall-loader','sshd-policy','tailscale-role'):
        return 'the detail names what differs; docs/secure/SECURITY.md lists the expected policy'
    return None


def summary(rows):
    count=lambda c:sum(1 for r in rows if r['category']==c)
    return {'health':'faults' if any(r['level']=='FAIL' for r in rows) else
            'attention' if any(r['level'] in ('WARN','DRIFT') for r in rows) else 'healthy',
            'coverage':'partial' if count('coverage') else 'full',
            'items':{'fault':count('fault'),'coverage':count('coverage'),'deferred':count('deferred'),'ok':count('ok')}}


def _service_name_from_memcg(memcg):
    """Extract a human-readable systemd unit/slice name from an oom_memcg path, or None for root/unknown."""
    if not isinstance(memcg,str) or not memcg or memcg=='/':
        return None
    unescaped=re.sub(r'\\x([0-9a-fA-F]{2})',lambda m:chr(int(m.group(1),16)),memcg)
    leaf=unescaped.rstrip('/').rsplit('/',1)[-1]
    if not leaf or not leaf.endswith(('.service','.scope','.slice')):
        return None
    if '@' in leaf and leaf.endswith('.service'):
        leaf=leaf.split('@',1)[0]+'@.service'
    return leaf


def parse_kernel_oom_kills(text):
    """Parse `journalctl -k -b --output=short-unix --grep=oom-kill:` lines into kill records."""
    kills=[]
    for line in str(text or '').splitlines():
        if 'oom-kill:' not in line:
            continue
        ts=None
        head=line.split(None,1)[0]
        try:
            ts=float(head)
        except ValueError:
            ts=None
        fields={}
        for part in line.split('oom-kill:',1)[1].split(','):
            if '=' in part:
                k,v=part.split('=',1)
                fields[k.strip()]=v.strip()
        constraint=fields.get('constraint')
        service=_service_name_from_memcg(fields.get('oom_memcg','')) if constraint=='CONSTRAINT_MEMCG' else None
        kills.append({'ts':ts,'constraint':constraint,'service':service})
    return kills


def kernel_oom_kills():
    """Read current-boot kernel OOM kill records, or None when the kernel journal cannot be read."""
    rc,out=capture(['journalctl','-k','-b','--output=short-unix','--grep=oom-kill:','--no-pager'])
    if rc!=0:
        return None
    return parse_kernel_oom_kills(out)


def oom_row(events, now, boot, root, path=BASELINE, *, kernel_kills=None):
    """OOM kills on the host since a baseline a root run writes (at most a day old), so one
    old kill does not warn until the next reboot. Kills proved to be inside a single service's
    own memory limit (CONSTRAINT_MEMCG) name that service and close after OOM_MEMCG_QUIET_S
    without a new kill; host-wide or unaccounted kills stay as strict as before."""
    kills=int(events.get('oom_kill','0'))
    base=None
    try:
        base=json.loads(path.read_text())
        if base.get('boot_id')!=boot:base=None
    except (OSError,ValueError,AttributeError):base=None
    if root and (base is None or now-base.get('at',0)>BASELINE_AGE):
        try:
            path.parent.mkdir(parents=True,exist_ok=True)
            tmp=path.with_name('.'+path.name+'.tmp')
            tmp.write_text(json.dumps({'boot_id':boot,'at':now,'oom_kill':kills}));tmp.chmod(0o644);tmp.replace(path)
        except OSError:pass
    new=kills if base is None else kills-int(base.get('oom_kill',0))
    if new>0 and kernel_kills is not None:
        base_at=base.get('at',0) if isinstance(base,dict) and isinstance(base.get('at'),(int,float)) else 0
        relevant=(list(kernel_kills) if base is None
                  else [k for k in kernel_kills if k.get('ts') is None or k['ts']>=base_at])
        if (len(relevant)>=new
                and all(k.get('ts') is not None and k.get('constraint')=='CONSTRAINT_MEMCG' and k.get('service')
                        for k in relevant)):
            active=[k for k in relevant if now-k['ts']<OOM_MEMCG_QUIET_S]
            if active:
                services=sorted({k['service'] for k in active})
                noun='kill' if len(active)==1 else 'kills'
                return ('WARN','workload-oom-events',
                        f"{len(active)} service memory-limit OOM {noun} in {', '.join(services)}")
            all_services=sorted({k['service'] for k in relevant})
            noun='kill' if len(relevant)==1 else 'kills'
            return ('PASS','workload-oom-events',
                    f"0 recent OOM kills ({len(relevant)} service memory-limit {noun} earlier: {', '.join(all_services)})")
    if base is None:
        return ('WARN' if kills else 'PASS','workload-oom-events',str(kills)+' OOM kills since boot (no baseline yet)')
    when=local_time(datetime.datetime.fromtimestamp(base['at'],datetime.timezone.utc))
    return ('WARN' if new>0 else 'PASS','workload-oom-events',
            str(max(new,0))+' OOM kills since '+when+(' ('+str(kills)+' this boot)' if kills else ''))


BROWSER_MEMORY_WARN=75   # percent of the slice's soft limit


def browser_memory_row(name,root):
    """Warn before a browser's memory is full: at its MemoryHigh, without swap, the kernel brakes every process of the
    slice, and agents can no longer connect to close a tab (#1341). Counts only what the kernel cannot free."""
    try:
        limit,used=(root/'memory.high').read_text().strip(),int((root/'memory.current').read_text())
        stat=dict(ln.split() for ln in (root/'memory.stat').read_text().splitlines())
        used-=sum(int(stat[k]) for k in ('active_file','inactive_file','slab_reclaimable'))
        if limit=='max':return ('PASS',name,'no memory limit')
        limit=int(limit)
    except FileNotFoundError:return ('PASS',name,'not running')
    except (OSError,ValueError,KeyError) as e:return ('NOT_TESTED',name,type(e).__name__)
    full=used*100>=limit*BROWSER_MEMORY_WARN
    return ('WARN' if full else 'PASS',name,f'{used/2**30:.1f} of {limit/2**30:.1f} GiB'+(
        '; at the limit the whole browser stalls' if full else ''))


def deferred_rows():
    """The owner's pending decisions: a newer kernel waiting for a reboot, and verified tool versions
    waiting for a pin release. Information, never faults."""
    from ce_core import reboot_pending
    rows=[]
    pending=reboot_pending()
    rows.append(('INFO' if pending else 'PASS' if pending is False else 'NOT_TESTED','reboot-pending',
                 ('a newer kernel is installed; running '+os.uname().release) if pending else
                 'the running kernel is the installed one' if pending is False else 'not inspectable here'))
    try:
        import ce_machine_update as mu
        state=mu.candidate_state()
        rows.append(('INFO' if state and state.get('pending') else 'PASS','tool-pins',
                     ('verified newer versions wait for a pin release: '+mu.describe_candidate(state))[:240]
                     if state and state.get('pending') else 'installed tools match their reviewed pins'))
    except Exception as e:
        rows.append(('NOT_TESTED','tool-pins','not inspectable here: '+type(e).__name__))
    return rows


def check_rows(*, monitor=False, full=False, auth=False, edge=False):
    """Shared probes for the full owner report and the routine monitor."""
    root=os.geteuid()==0
    rows=[]
    def add(level,check,detail): rows.append(dict(level=level,check=check,detail=detail))
    def test(ok,check,detail,bad='FAIL'): add('PASS' if ok else bad,check,detail)
    def probe(rc,out,ok,check,detail,bad='FAIL'):
        # A refused probe is not a machine verdict; only an answered probe may PASS or FAIL.
        if inspectable(rc,out): test(ok,check,detail,bad)
        else: add('NOT_TESTED',check,'Not inspectable from this context (no sudo/system bus); run in an owner shell.')
    if not monitor:
        test(socket.gethostname().split('.')[0]==DEV_HOST,'identity',socket.gethostname())
        test('lts' in os.uname().release,'lts-kernel',os.uname().release)
        rc,o=capture(privileged(['bootctl','is-installed'])); probe(rc,o,rc==0,'efi-loader-installed',o or ('yes' if rc==0 else 'not verified'))
    for p in ('/','/boot','/home','/tmp'):
        if not monitor:
            rc,o=capture(['findmnt','-n','-o','SOURCE,FSTYPE,OPTIONS','--mountpoint',p])
            test(rc==0,'mount:'+p,o)
        u=shutil.disk_usage(p); pc=100*u.used/u.total
        add('FAIL' if pc>=95 else 'WARN' if pc>=85 else 'PASS','space:'+p,
            f'{u.free/2**30:.1f} GiB available, {pc:.1f}% used')
        v=os.statvfs(p); inode=100*(v.f_files-v.f_ffree)/v.f_files if v.f_files else 0
        add('WARN' if inode>85 else 'PASS','inodes:'+p,f'{inode:.1f}% used')
    if not monitor:
        size=claude_scratch_bytes(CLAUDE_TMP_BASE)/2**30
        add('WARN' if size>CLAUDE_SCRATCH_WARN_GIB else 'PASS','claude-scratch',
            f'{size:.1f} GiB in {CLAUDE_TMP_BASE} (WARN above {CLAUDE_SCRATCH_WARN_GIB} GiB)')
        rc,swap=capture(['swapon','--noheadings','--show']); test(rc==0 and not swap,'guest-swap','none' if not swap else swap)
    mem={}
    for ln in pathlib.Path('/proc/meminfo').read_text().splitlines():
        parts=ln.split(); mem[parts[0].rstrip(':')]=int(parts[1])
    add('WARN' if mem['MemAvailable']<4*1024**2 else 'PASS','memory',
        f"{mem['MemAvailable']/1024**2:.1f} GiB available / {mem['MemTotal']/1024**2:.1f} GiB total")
    if not monitor:
        test(os.cpu_count()==DEV_VCPU,'cpu-allocation',f'{os.cpu_count()} logical CPUs visible; load {os.getloadavg()}')
        ram_gib=mem['MemTotal']/1024**2
        test((60<=ram_gib<=66) or (75<=ram_gib<=81),'ram-allocation',
             f'{ram_gib:.1f} GiB visible; expected ~64 GiB now or ~80 GiB after expansion')
        for key in ('cpu','memory','io'):
            p=pathlib.Path('/proc/pressure')/key
            if p.exists(): add('INFO','pressure:'+key,p.read_text().strip())
    services = ('NetworkManager','vmtoolsd','sshd','tailscaled','orca-serve',
                'ce-preview-local-expire.timer','ce-project-audit.timer','fstrim.timer')
    for svc in services:
        if monitor and svc in ('vmtoolsd', 'fstrim.timer'):
            continue
        rc,o=capture(['systemctl','is-active',svc]); probe(rc,o,rc==0,'service:'+svc,o)
    rc,o=capture(['systemctl','--failed','--no-legend','--no-pager']); probe(rc,o,rc==0 and not o.strip(),'failed-units',o or 'none')
    rc,o=capture(['timedatectl','show','-p','NTPSynchronized','--value']); probe(rc,o,o=='yes','clock-synchronized',o,'WARN')
    version_warnings = []

    def record_tailscale_warning(line):
        if 'client version' in line and 'tailscaled server version' in line:
            version_warnings.append(line)
        else:
            add('WARN','tailscale-diagnostic',line)

    def without_tailscale_warnings(output):
        while output.startswith(('Warning:', '# Warning:')):
            warning, _, output = output.partition('\n')
            record_tailscale_warning(warning)
            output = output.lstrip()
        return output

    rc,o=capture(['tailscale','ip','-4']); o=without_tailscale_warnings(o)
    test(rc==0 and o.startswith('100.'),'tailscale-ip',o)
    rc,o=capture(['tailscale','status','--json'])
    if rc==0:
        try:
            from ce_tailnet import parse_status
            d=parse_status(o); test(d['backend_state']=='Running','tailscale-state',d['backend_state'])
            add('INFO','tailscale-health',d['health'])
            for diagnostic in d['diagnostics']:
                record_tailscale_warning(diagnostic)
        except (ValueError, TypeError): add('WARN','tailscale-state','Cannot parse structured status')
    if not monitor:
        # Read prefs only internally; do NOT serialize keys/profile/invites into output.
        rc,o=capture(privileged(['tailscale','debug','prefs']))
        o=without_tailscale_warnings(o)
        if rc==0:
            try:
                d=json.loads(o); test(not d.get('RunSSH') and not d.get('AdvertiseRoutes') and not d.get('ExitNodeID') and not d.get('ExitNodeIP'),
                                    'tailscale-role','Expected ordinary node, OpenSSH, no routing/exit node')
            except json.JSONDecodeError: add('WARN','tailscale-role','Cannot parse preferences')
        else: add('NOT_TESTED','tailscale-role','Noninteractive sudo unavailable; role was not inspected.')
        from ce_tailnet import listener as tailscale_listener, firewall as direct_firewall
        for label, result in (('tailscale-udp-listener', tailscale_listener()),
                              ('tailscale-direct-ingress', direct_firewall())):
            add(result['status'], label, result['detail'])
        add('INFO', 'tailscale-wan-ingress',
            'Expected '+INGRESS+'; router state is external and NOT_TESTED.')
    if version_warnings:
        add('WARN','tailscale-version',version_warnings[0])
    rc,o=capture(privileged(['/usr/bin/sshd','-T']))
    errors=sshd_violations(o) if rc==0 else ['sshd -T exited '+str(rc)+': '+((o.splitlines() or ['no output'])[0])]
    probe(rc,o,not errors,'sshd-policy','; '.join(errors) if errors else 'Seven directives checked; usernames retain case; extra AllowUsers rejected.')
    rc,o=capture(privileged(['nft','-j','list','table','inet',firewall_table('dev')]))
    try: errors=firewall_violations(json.loads(o),'dev') if rc==0 else ['nft list exited '+str(rc)+': '+((o.splitlines() or ['no output'])[0])]
    except (ValueError,TypeError,KeyError): errors=['Cannot parse OS firewall JSON']
    probe(rc,o,not errors,'firewall','; '.join(errors) if errors else 'Exact OS rule structure and default policies checked; other owners untouched.')
    rc,o=capture(['systemctl','show','nftables.service','-p','UnitFileState','-p','Result','-p','ExecMainStatus'])
    nf=unit_properties(o)
    probe(rc,o,rc==0 and nf.get('UnitFileState')=='enabled' and nf.get('Result')=='success' and nf.get('ExecMainStatus')=='0','firewall-loader','Enabled successful oneshot plus loaded rules; active is not required.')
    from ce_network import query
    dns=query()
    test(dns['healthy'],'dns-default',dns)
    if not monitor:
        from ce_orca import status as orca_status
        try:
            for row in orca_execution_rows(orca_status()):add(*row)
        except (OSError,ValueError,KeyError) as e:add('FAIL','orca-owner-runtime',type(e).__name__+': '+str(e))
        level,detail=standalone_acceptance();add(level,'standalone-agent-boundary',detail)
    # Imported here, not at module load: a release without Hermes keeps a working doctor.
    try:
        import ce_hermes
        rows.extend(ce_hermes.doctor_rows(monitor=True) if monitor else ce_hermes.doctor_rows())
    except Exception as e:add('NOT_TESTED','hermes',type(e).__name__+': '+str(e)[:200])
    if not monitor:
        try:
            import ce_browser
            rows.extend(ce_browser.doctor_rows())
        except Exception as e:add('NOT_TESTED','browser',type(e).__name__+': '+str(e)[:200])
        rc,o=capture(['systemctl','show','ce-workloads.slice','-p','MemoryCurrent','-p','MemoryHigh','-p','MemoryMax','-p','CPUQuotaPerSecUSec'])
        add('INFO','aggregate-resource-limits',o)
    # The kernel's total for the whole host: when /tmp fills memory, the process killed can be in any slice (#1281).
    p=pathlib.Path('/proc/vmstat')
    if p.exists():
        events=dict(ln.split() for ln in p.read_text().splitlines())
        k_kills=kernel_oom_kills() if int(events.get('oom_kill','0')) else ()
        add(*oom_row(events,iso_now().timestamp(),boot_id(),root,kernel_kills=k_kills))
    for name in ('browser',):
        add(*browser_memory_row('browser-memory:'+name,pathlib.Path('/sys/fs/cgroup/ce.slice/ce-'+name+'.slice')))
    if not monitor:
        for row in deferred_rows():add(*row)
        # Developer tools, provider logins and the edge key are the owner's: under sudo they are
        # probed as j3w1 with the owner's PATH and home, never with root's.
        import ce_toolchain
        for row in tool_rows(ce_toolchain._restricted() or hermes_observation()):add(*row)
        from ce_core import INSTALLED; add(*install_row(INSTALLED))
        add(*node_row(INSTALLED))
        rc,php=capture(['php','-r','echo PHP_VERSION;']); test(php.startswith('8.5.'),'php-major',php,'WARN')
        rc,py=capture(['python','-c','import sys; print(sys.version_info >= (3,13))']); test(py=='True','python-requirement','Requires >=3.13')
        # A marker file is not evidence that the executable it names is the one that runs.
        # Compare every source of Orca version truth and fail on disagreement.
        sources={}
        marker=ORCA_ROOT/'VERSION'
        try:sources['marker']=marker.read_text().strip() if marker.is_file() else None
        except OSError as e:sources['marker']='unreadable: '+type(e).__name__
        try:
            target=(ORCA_ROOT/'current').resolve()
            sources['symlink']=target.name if target.exists() else None
        except OSError:sources['symlink']=None
        rc,ver=capture(['orca-ide','--version'],timeout=15)
        sources['executable']=ver.splitlines()[0].strip() if rc==0 and ver else None
        seen={k:v for k,v in sources.items() if v}
        normal={k:('v'+v if not v.startswith('v') else v) for k,v in seen.items()}
        if len(seen)<len(sources):
            add('FAIL','orca-installed-release','Orca version could not be established from every source: '+json.dumps(sources))
        elif len(set(normal.values()))!=1:
            add('FAIL','orca-installed-release','Orca version sources disagree: '+json.dumps(sources)+'; the running executable is authoritative, not the marker.')
        else:
            add('PASS','orca-installed-release',next(iter(normal.values()))+' (marker, current symlink and executable agree)')
        # Orca resolves a workspace root as hostSettingOverrides[host].defaultWorktreeLocation
        # ?? workspaceDir, and for a REMOTE host that override lives in the connecting
        # client's profile, not here. So this host can never see the value that governs
        # worktrees created over the wire, and must not report a verdict as if it could.
        try:
            roots=orca_workspace_roots()
        except Exception as e:
            roots=None;detail='not inspectable: '+type(e).__name__
        if roots is None:
            add('NOT_TESTED','orca-workspace-writable',detail+'; run in an owner shell.')
        else:
            add(*orca_workspace_verdict(roots,HOME))
            add('INFO','orca-workspace-scope','Worktrees created by a remote client follow that client\'s '
                'hostSettingOverrides[<host>].defaultWorktreeLocation, which this host cannot read. Verify by '
                'creating one disposable worktree from Orca and confirming it appears under '+str(HOME/'worktrees')+'.')
        pin=orca_pin()
        if pin and seen.get('executable'):
            running=normal['executable']
            test(pin==running,'orca-release-pin',
                 'Installed release matches the reviewed toolchain pin '+pin if pin==running
                 else running+' is installed and the reviewed pin is '+pin+'; the next pin release records it.','INFO')
    # Capture locally but never print the raw reply: it may contain pairing data.
    rc,reply=capture(['orca-ide','status','--json'],timeout=15)
    try:
        parsed=json.loads(reply);valid_reply=isinstance(parsed,dict) and parsed.get('ok',True) is not False
    except (json.JSONDecodeError,TypeError): valid_reply=False
    test(rc==0 and valid_reply,'orca-ipc','CLI IPC responds with structured status' if rc==0 and valid_reply else 'Orca IPC not verified; inspect privately')
    rc,listener=capture(['ss','-H','-lnt','sport = :6768'])
    test(rc==0 and bool(listener),'orca-listener','TCP/6768 listener present' if listener else 'No TCP/6768 listener')
    if root:
        import ce_admin_store
        import ce_orca_restart
        try:
            noted=ce_orca_restart.baseline_row(ce_admin_store.Store())
        except (OSError,ValueError,ce_admin_store.StoreError):noted=None  # The administrator's own checks report its store.
        if noted:add(*noted)

    if monitor:
        return rows

    # In process, not through $PATH, so the doctor uses the same audit implementation
    # as the command registry.
    try: rows.extend(ce_projects.audit(full))
    except Exception as e: add('FAIL','workspace-doctor',type(e).__name__+': '+str(e))
    for d in records(LOCAL_REG):
        expired=utc_parse(d['expires_at'])<=iso_now()
        rc,_=capture(['systemctl','is-active','ce-preview-'+d['id']+'.service'])
        add('WARN' if expired or rc else 'PASS','preview:'+d['id'],{'expires_at':d['expires_at'],'service_active':rc==0,'hostname':d['hostname']})
    if auth:
        for row in auth_rows(): add(*row)
    if edge:
        for row in edge_rows(): add(*row)
    if full:
        rc,_=capture(['curl','--fail','--silent','--max-time','15','--output','/dev/null','https://archlinux.org'])
        test(rc==0,'https-egress','Arch HTTPS probe','WARN')
        rc,o=capture(['systemctl','is-enabled','fstrim.timer']); test(rc==0,'trim-enabled',o)
        rc,o=capture(['lsblk','-D','-o','NAME,DISC-GRAN,DISC-MAX']); add('INFO','trim-capability',o)
    add('INFO','host-only-checks','ESXi CPU Ready, actual datastore free space, snapshots and ballooning need Host Client/esxtop; guest free space is not datastore free space.')
    add('INFO','credentials','No secrets, complete environments, private keys or pairing invites are included.')
    return rows


def main(argv=None):
    ap=argparse.ArgumentParser(prog='omctl host check'); ap.add_argument('--json',action='store_true'); ap.add_argument('--auth',action='store_true')
    ap.add_argument('--edge',action='store_true'); ap.add_argument('--full',action='store_true')
    ap.add_argument('--details',action='store_true'); args=ap.parse_args(argv)
    root=os.geteuid()==0
    rows=check_rows(full=args.full, auth=args.auth, edge=args.edge)
    for r in rows:
        r['id']=r['check'];r['category']=category(r)
        hint=remedy(r,root)
        if hint:r['remedy']=hint
    not_tested=sum(r['level']=='NOT_TESTED' for r in rows)
    where=('the owner\'s tools and logins run in your own shell (omctl host check --auth)' if root
           else 'sudo omctl host check runs the root-only ones')
    result={'schema_version':2,'generated_at':iso_now().isoformat(),'host':socket.gethostname(),
            'passed':not any(r['level'] in ('FAIL','WARN','DRIFT') for r in rows),'not_tested':not_tested,
            'summary':summary(rows),
            'scope':('PARTIAL: %d checks could not run in this context (NOT_TESTED); nothing is claimed about them; '%not_tested
                     +where if not_tested else 'Configured guest checks; a NOT_TESTED row is one that could not run here'),
            'checks':rows}
    if args.json:
        print(json.dumps(result,indent=2))
    else:
        from ce_dev.style import echo
        echo(render(result,args.details))
    return 2 if any(r['level']=='FAIL' for r in rows) else 1 if any(r['level'] in ('WARN','DRIFT') for r in rows) else 0


def render(result, details=False):
    """The owner's view: the verdict, then only what needs attention, each with its next step.
    --details prints every row."""
    def detail(row):
        value=row['detail']
        if row['check'].startswith('preview:') and isinstance(value,dict):
            value={**value,'expires_at':local_time(value.get('expires_at'))}
        return str(value)
    rows=result['checks'];s=result['summary']
    if details:
        return '\n'.join(f"{r['level']:4} {r['check']}: {detail(r)}" for r in rows)+(
            '\n'+result['scope'] if result['not_tested'] else '')
    lines=['Host check: '+s['health']+' · '+str(s['items']['ok'])+' passed · coverage '+s['coverage']]
    for title,cat in (('Needs attention','fault'),('Your decisions (not faults)','deferred'),('Not checked here','coverage')):
        picked=[r for r in rows if r['category']==cat]
        if not picked:continue
        lines+=['',title+':']
        for r in picked:
            lines.append(f"  {r['level']:4} {r['check']}: {detail(r)[:200]}"+(' → '+r['remedy'] if r.get('remedy') else ''))
    if result['not_tested']:lines+=['',result['scope']]
    lines.append('Every row: omctl host check --details')
    return '\n'.join(lines)
