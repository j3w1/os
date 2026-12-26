"""DNS preflight preserves DNS status/sections; no silent resolver changes."""
import argparse,ipaddress,json,os,pathlib,re,subprocess,time
from ce_core import _DEPLOY, ROLLBACK,capture,run,atomic,role_of_host,take_apply
from ce_dev.style import echo


def parse_dig(text):
    match=re.search(r'status:\s*([A-Z]+)',text)
    result={'status':match.group(1) if match else 'NO_RESPONSE','answer':[],'authority':[]}
    section=None
    for line in text.splitlines():
        if line.startswith(';; ANSWER SECTION:'):section='answer';continue
        if line.startswith(';; AUTHORITY SECTION:'):section='authority';continue
        if line.startswith(';;'):section=None;continue
        if section and line.strip() and not line.startswith(';'):result[section].append(line.strip())
    return result


# A public zone apex controls resolver health independently of deployment DNS.
def query(server=None,name='example.com',rtype='NS'):
    args=['dig','+time=3','+tries=1',name,rtype]
    if server:args+=['@'+server]
    # Allow spawn/load overhead and multiple configured resolvers beyond dig's own wait.
    started=time.monotonic()
    error=None
    try:
        p=run(args,check=False,timeout=15,stdin=subprocess.DEVNULL,
              stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
        rc,text=p.returncode,p.stdout.strip()
        status=None
        if rc and re.search(r'\b(?:timed out|connection timeout)\b',text,re.I):
            status,error='TIMEOUT',text
    except subprocess.TimeoutExpired as e:
        rc,text,status,error=None,'','TIMEOUT',type(e).__name__+': '+str(e)
    except OSError as e:
        rc,text,status,error=None,'','SPAWN_ERROR',type(e).__name__+': '+str(e)
    elapsed=time.monotonic()-started
    d=parse_dig(text);d.update(server=server or 'default',name=name,type=rtype,exit_code=rc)
    d['elapsed_s']=round(elapsed,3)
    if status:d['status']=status
    if rc and d['status']=='NO_RESPONSE':error=text
    if error:d['error']=error
    d['healthy']=rc==0 and d['status']=='NOERROR' and (rtype=='TXT' or bool(d['answer']))
    return d


def check(quick=False):
    servers=[None]
    if not quick:
        for line in pathlib.Path('/etc/resolv.conf').read_text().splitlines():
            if line.startswith('nameserver '):servers.append(line.split()[1])
        servers+=['1.1.1.1','8.8.8.8']
    rows=[query(s) for s in dict.fromkeys(servers)]
    return {'dns_queries':rows,'default_healthy':rows[0]['healthy'],
            'note':'TXT absence outside an active challenge is not an error. Search suffixes do not make public resolvers serve private LAN names.'}


def default_device():
    """The interface of the one IPv4 default route; a fresh VMXNET3 card is not always ens34."""
    rc,out=capture(['ip','-j','-4','route','show','default'])
    if rc:raise ValueError('Cannot read the default route; name the interface with --device.')
    try:devices=sorted({r['dev'] for r in json.loads(out or '[]') if r.get('dev')})
    except (ValueError,TypeError,KeyError):raise ValueError('Cannot parse the default route; name the interface with --device.')
    if len(devices)!=1:
        raise ValueError(('No default route' if not devices else 'Several default routes ('+', '.join(devices)+')')+'; name the interface with --device.')
    return devices[0]


def fix_dns(device,servers,apply=False):
    device=device or default_device()
    if not re.fullmatch(r'[A-Za-z0-9_.:-]+',device):raise ValueError('Invalid interface.')
    for s in servers:ipaddress.IPv4Address(s)
    rc,uuid=capture(['nmcli','-g','GENERAL.CON-UUID','device','show',device])
    if rc or not re.fullmatch(r'[a-fA-F0-9-]{36}',uuid):raise ValueError('Cannot determine active NetworkManager connection UUID.')
    results=[query(s) for s in servers]
    if not all(x['healthy'] for x in results):raise ValueError('Candidate DNS server failed NS test: '+json.dumps(results))
    fields=['ipv4.ignore-auto-dns','ipv4.dns','ipv4.dns-search','ipv6.ignore-auto-dns']
    old={}
    for f in fields:
        rc,value=capture(['nmcli','-g',f,'connection','show',uuid])
        if rc:raise ValueError('Cannot capture NetworkManager property '+f)
        old[f]=value
    print(json.dumps({'connection_uuid':uuid,'device':device,'before':old,'proposed_dns':servers,
                      'private_dns_warning':'Private LAN DNS may need a split-DNS profile; ceintranet is only a search suffix.'},indent=2))
    if not apply:echo('PLAN ONLY. Repeat with apply at the end after reviewing private DNS needs.');return
    if os.geteuid()!=0:raise ValueError('Use sudo for DNS changes.')
    if role_of_host() is None:
        raise ValueError('DNS apply is allowed only on the documented OS VMs.')
    from ce_manage import confirm
    confirm('Reapply only the reviewed DNS properties on this connection; IP, gateway and VPN remain unchanged.', 'APPLY-DNS')
    backup=ROLLBACK/('dns-'+str(__import__('time').time_ns())+'.json')
    atomic(backup,json.dumps({'uuid':uuid,'device':device,'properties':old},indent=2)+'\n',0o600)
    try:
        run(['nmcli','connection','modify',uuid,'ipv4.ignore-auto-dns','yes','ipv4.dns',','.join(servers),
             'ipv4.dns-search',old['ipv4.dns-search'],'ipv6.ignore-auto-dns','yes'])
        # No connection down/up, NetworkManager restart or hand-written resolv.conf.
        run(['nmcli','device','reapply',device])
        if not query()['healthy']:raise ValueError('Default DNS did not pass after reapply.')
    except Exception:
        argv=['nmcli','connection','modify',uuid]
        for k,v in old.items():argv += [k,v]
        run(argv,check=False);run(['nmcli','device','reapply',device],check=False)
        raise
    echo('DNS updated and verified. No IP/gateway or VPN setting was changed.')


def main(argv=None):
    ap=argparse.ArgumentParser(prog='omctl link dns',description=__doc__);sp=ap.add_subparsers(dest='action',required=True)
    a=sp.add_parser('check');a.add_argument('--json',action='store_true');a.add_argument('--quick',action='store_true')
    a=sp.add_parser('fix-dns');a.add_argument('--device',default=None);a.add_argument('--servers',nargs='+',default=['1.1.1.1','1.0.0.1'])
    a=sp.add_parser('challenge');a.add_argument('--resolver',default='8.8.8.8')
    argv,applied=take_apply(argv);a=ap.parse_args(argv)
    if a.action=='fix-dns':fix_dns(a.device,a.servers,applied);return 0
    if a.action=='challenge':
        print(json.dumps(query(a.resolver,'_acme-challenge.' + _DEPLOY['preview']['address'],'TXT'),indent=2));return 0
    d=check(a.quick)
    if a.json:print(json.dumps(d,indent=2))
    else:
        for r in d['dns_queries']:echo(f"{'PASS' if r['healthy'] else 'FAIL'} DNS {r['server']}: {r['status']}; {len(r['answer'])} answers")
        echo(d['note'])
        if not d['default_healthy']:echo('Use omctl link dns fix-dns to review a proposed change; never silently rewrite router/VPN DNS.')
    return 0 if d['default_healthy'] else 2
