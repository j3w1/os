"""Read-only role-aware admission checks. A missing fact is not a PASS."""
import argparse,json,pathlib,shutil,socket
from ce_core import DEV_LAN,EDGE_LAN,HOSTS,OWNER,ROLES,capture,inspectable
from ce_network import query

LAN={'dev':DEV_LAN,'edge':EDGE_LAN}


def checks(role,offline=False):
    """The admission rows for a role: [{status, check, detail}], each PASS, WARN, FAIL or NOT_TESTED."""
    out=[]
    def add(ok,key,detail,warn=False):out.append({'status':'PASS' if ok else ('WARN' if warn else 'FAIL'),'check':key,'detail':detail})
    def not_tested(key,detail):out.append({'status':'NOT_TESTED','check':key,'detail':detail})
    def probe(rc,o,ok,key,detail,warn=False):
        # A refused probe stays NOT_TESTED; a missing fact is never graded PASS or FAIL.
        if inspectable(rc,o):add(ok,key,detail,warn)
        else:not_tested(key,'Not inspectable from this context; run in an owner shell.')
    expected=HOSTS[role];ip=LAN[role]
    add(socket.gethostname().split('.')[0]==expected,'hostname','Expected '+expected+'; observed '+socket.gethostname())
    add(pathlib.Path('/etc/arch-release').exists(),'distribution','Arch Linux required; never run Debian migration commands.')
    rc,o=capture(['id',OWNER]);add(rc==0,'owner',o)
    if role=='dev':
        import ce_context
        context=ce_context.inspect()
        if 'error' in context:not_tested('execution-context','Execution context could not be inspected.')
        else:add(True,'execution-context',context['mode']+'; '+context['local_privilege_note'])
    rc,o=capture(['ip','-j','-4','address']);add(rc==0 and ip in o,'lan-address','Expected '+ip+' via a router reservation; mismatches require explicit network configuration, not guessing.')
    rc,o=capture(['swapon','--show','--noheadings']);add(rc==0 and not o,'swap','No swap/zram; inspect any existing device before disabling it.')
    rc,o=capture(['timedatectl','show','-p','NTPSynchronized','--value']);probe(rc,o,rc==0 and o=='yes','time','Guest NTP synchronization (independent of ESXi time).')
    add(pathlib.Path('/sys/firmware/efi').exists(),'efi','EFI boot required for the supplied systemd-boot procedure.')
    rc,o=capture(['findmnt','-n','-o','SOURCE,FSTYPE','--mountpoint','/home'])
    if role=='dev':add(rc==0 and o.endswith('ext4') and shutil.disk_usage('/home').total>600_000_000_000,'large-home',o or 'Pending: prepare /home before foundation.',True)
    add(shutil.which('vim') is not None,'editor','Vim required before using sudoedit; visudo remains the sudoers validator.',True)
    rc,o=capture(['systemctl','is-active','orca-serve']);probe(rc,o,rc!=0,'no-running-orca','Stop/drain Orca before a foundation or binary upgrade.',True)
    if not offline:
        d=query();add(d['healthy'],'dns-default',d)
    else:not_tested('dns-default','Offline requested.')
    if role=='edge':
        rc,o=capture(['systemctl','is-active','httpd']);probe(rc,o,rc!=0,'no-apache-listener','Nginx only; Apache is not a TLS/preview dependency.')
    return out


def main(argv=None):
    ap=argparse.ArgumentParser(prog='omctl link preflight',description=__doc__);ap.add_argument('role',choices=ROLES);ap.add_argument('--json',action='store_true');ap.add_argument('--offline',action='store_true');a=ap.parse_args(argv)
    rows=checks(a.role,a.offline)
    result={'role':a.role,'checks':rows,'passed':not any(x['status']=='FAIL' for x in rows),'changes_made':False}
    if a.json:print(json.dumps(result,indent=2))
    else:
        from ce_dev.style import echo
        echo('\n'.join(x['status']+' '+x['check']+': '+str(x['detail']) for x in rows))
    return 2 if not result['passed'] else (1 if any(x['status'] in ('WARN','NOT_TESTED') for x in rows) else 0)
