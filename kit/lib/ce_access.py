"""Two-phase SSH/nftables policy changes, with bounded automatic rollback."""
import argparse,json,pathlib,socket,time,uuid
from ce_core import EDGE_LAN,ENTRY,HOME,HOSTS,INSTALLED,OWNER,ROLES,VAR,WORKSTATIONS,_DEPLOY,atomic,capture,run,lock,require_host
from ce_dev.style import echo
from ce_manage import confirm
from ce_policy import sshd_violations
GATEWAY_ENABLED=bool(_DEPLOY['gateway']['enabled'])
STATE=VAR/'access-transaction'
SSH=pathlib.Path('/etc/ssh/sshd_config');DROP=pathlib.Path('/etc/ssh/sshd_config.d/00-ce-dev.conf');NFT=pathlib.Path('/etc/nftables.conf');TAILSCALE_IF=pathlib.Path('/sys/class/net/tailscale0')

from ce_firewall import table as role_table

def _validated_owner(owner=None) -> str:
    import ce_settings
    value = OWNER if owner is None else owner
    err = ce_settings._check_value(ce_settings._BY_SECTION['']['linux_user'], value)
    if err:
        raise ValueError(err)
    return value


def _authorized_keys_path() -> pathlib.Path:
    return HOME / '.ssh' / 'authorized_keys'


def ssh_text(role):
    owner = _validated_owner()
    return f'''PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
PubkeyAuthentication yes
AuthenticationMethods publickey
AllowUsers {owner}
X11Forwarding no
AllowAgentForwarding no
AllowTcpForwarding local
GatewayPorts no
PermitTunnel no
PermitEmptyPasswords no
MaxAuthTries 3
LoginGraceTime 30
ClientAliveInterval 60
ClientAliveCountMax 5
'''

def nft_text(role):
    table=role_table(role)
    dev_allowed='    iifname "tailscale0" tcp dport {22,6768} accept\n'
    if GATEWAY_ENABLED and EDGE_LAN:
        dev_allowed+='    ip saddr '+EDGE_LAN+' tcp dport 20000-20999 accept\n'
    allowed={'dev':dev_allowed,
             'edge':'    iifname "tailscale0" tcp dport 22 accept\n    tcp dport {80,443} accept\n'}[role]
    return '''#!/usr/bin/nft -f
# OS owns only its inet table. Never flush another component's rules.
destroy table inet '''+table+'''
table inet '''+table+''' {
  chain input {
    type filter hook input priority 10; policy drop;
    iifname "lo" accept
    ct state established,related accept
    ct state invalid drop
    ip protocol icmp accept
    meta l4proto ipv6-icmp accept
    udp sport 67 udp dport 68 accept
    udp sport 547 udp dport 546 accept
'''+allowed+'''    udp dport 41641 accept
  }
  chain forward { type filter hook forward priority 10; policy drop; }
  chain output { type filter hook output priority 10; policy accept; }
}
'''

def paths():return [SSH,DROP,NFT]

def restore(record):
    for p in paths():
        d=record['files'][str(p)]
        if d is None:p.unlink(missing_ok=True)
        else:atomic(p,d,0o644)
    table=role_table(record['role'])
    tmp=STATE/'restore.nft'
    atomic(tmp,'destroy table inet '+table+'\n'+record['old_table'],0o600)
    run(['nft','-c','-f',str(tmp)]);run(['nft','-f',str(tmp)])
    run(['/usr/bin/sshd','-t']);run(['systemctl','reload','sshd'])
    record['state']='ROLLED_BACK';atomic(STATE/'transaction.json',json.dumps(record),0o600)
    echo('Previous targeted SSH/firewall state restored. No other nftables tables were flushed.')

def main(argv=None):
    ap=argparse.ArgumentParser(prog='omctl link access',description=__doc__);ap.add_argument('role',choices=ROLES);ap.add_argument('action',choices=['plan','apply','commit','rollback','status']);ap.add_argument('--nonce');a=ap.parse_args(argv)
    require_host(HOSTS[a.role])
    p=STATE/'transaction.json'
    if a.action=='plan':echo(ssh_text(a.role));echo(nft_text(a.role));return 0
    if a.action=='status':
        rec=json.loads(p.read_text()) if p.exists() else None
        print(json.dumps({k:v for k,v in (rec or {'state':'NONE'}).items() if k not in ('files','old_table')},indent=2));return 0
    owner = _validated_owner() if a.action in ('apply', 'commit') else None
    STATE.mkdir(parents=True,exist_ok=True,mode=0o700)
    with lock(str(STATE/'lock')):
        rec=json.loads(p.read_text()) if p.exists() else None
        if a.action in ('commit','rollback'):
            if not rec or rec['state']!='ARMED':raise ValueError('No transaction is armed.')
            if a.action=='rollback':restore(rec);return 0
            if a.nonce!=rec['nonce']:raise ValueError('Commit requires the nonce printed when this transaction was armed.')
            rc,out=capture(['sudo','-n','/usr/bin/sshd','-T'])
            if rc or sshd_violations(out, owner=owner):raise ValueError('Effective SSH policy is not the intended policy; do not commit.')
            run([str(INSTALLED/'bin/ce-firewall-check'),a.role])
            run(['systemctl','stop','ce-access-rollback.timer'])
            rec['state']='COMMITTED';atomic(p,json.dumps(rec),0o600)
            run(['systemctl','enable','nftables','sshd'])
            echo('Access policy committed. Keep independent ESXi console recovery available.');return 0
        if rec and rec['state']=='ARMED':raise ValueError('Another access test is armed; commit it or wait for rollback.')
        if not TAILSCALE_IF.exists():raise ValueError('Tailscale is not enrolled.')
        keys=_authorized_keys_path()
        if not keys.is_file() or not keys.stat().st_size:raise ValueError('Install and TEST an owner workstation public key first ('+', '.join(WORKSTATIONS)+').')
        for f in paths():
            if f.is_symlink():raise ValueError('Unexpected configuration symlink: '+str(f))
        table=role_table(a.role)
        rc,oldtable=capture(['nft','list','table','inet',table])
        if rc and 'No such file' not in oldtable:raise ValueError('Cannot inspect existing policy: '+oldtable)
        confirm('This changes only '+socket.gethostname()+' SSH and its OS firewall table. A five-minute rollback is armed. Prove a NEW key-only login from your workstation; keep the console available. Registered workstations: '+', '.join(WORKSTATIONS)+'.','APPLY-ACCESS')
        rec={'role':a.role,'state':'ARMED','nonce':uuid.uuid4().hex[:12],'started':time.time(),'old_table':oldtable if rc==0 else '', 'files':{str(f):f.read_text() if f.exists() else None for f in paths()}}
        atomic(p,json.dumps(rec),0o600)
        capture(['systemctl','stop','ce-access-rollback.timer','ce-access-rollback.service'])
        capture(['systemctl','reset-failed','ce-access-rollback.service'])
        run(['systemd-run','--collect','--unit=ce-access-rollback','--on-active=5m',str(ENTRY),'link', 'access',a.role,'rollback','apply'])
        try:
            text=SSH.read_text()
            include='Include /etc/ssh/sshd_config.d/*.conf'
            if not any(l.strip()==include for l in text.splitlines()):atomic(SSH,include+'\n'+text)
            atomic(DROP,ssh_text(a.role));atomic(NFT,nft_text(a.role))
            run(['/usr/bin/sshd','-t']);run(['nft','-c','-f',str(NFT)]);run(['nft','-f',str(NFT)]);run(['systemctl','reload','sshd'])
            rc,out=capture(['/usr/bin/sshd','-T'])
            if rc or sshd_violations(out, owner=owner):raise ValueError('An existing SSH directive/Match block conflicts; restored rather than weakening policy.')
        except BaseException:
            restore(rec);raise
        echo('Open a NEW workstation SSH connection; test key access and denied password login. Repeat from other registered workstations when online ('+', '.join(WORKSTATIONS)+'). Then, within FIVE minutes:')
        echo('sudo omctl link access '+a.role+' commit --nonce '+rec['nonce']+' apply')
    return 0
