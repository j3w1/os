"""Structural validation of the OM-owned nftables table (never Tailscale tables)."""
import json
from om_core import EDGE_LAN, PREVIEW_PORTS, _DEPLOY
GATEWAY_ENABLED = bool(_DEPLOY['gateway']['enabled'])

#: The nftables table this kit owns on each role. Tailscale's tables are never touched.
TABLES = {'dev': 'om_dev'}


def table(role):
    if role not in TABLES:
        raise ValueError('Invalid firewall role.')
    return TABLES[role]

def match(left,right,op='=='):return {'match':{'op':op,'left':left,'right':right}}
def payload(protocol,field):return {'payload':{'protocol':protocol,'field':field}}
def rule(*expr,verdict='accept'):return list(expr)+[{verdict:None}]

def signature(expr):
    # Counter values are observations, not access policy. Everything else is exact.
    return json.dumps([e for e in expr if 'counter' not in e],sort_keys=True,separators=(',',':'))

def expectations(role):
    base=[rule(match({'meta':{'key':'iifname'}},'lo')),
          rule(match({'ct':{'key':'state'}},['established','related'],'in')),
          rule(match({'ct':{'key':'state'}},'invalid','in'),verdict='drop'),
          rule(match(payload('ip','protocol'),'icmp')),
          rule(match({'meta':{'key':'l4proto'}},'ipv6-icmp')),
          rule(match(payload('udp','sport'),67),match(payload('udp','dport'),68)),
          rule(match(payload('udp','dport'),41641))]
    dhcp6=rule(match(payload('udp','sport'),547),match(payload('udp','dport'),546))
    if role=='dev':
        base+=[dhcp6,rule(match({'meta':{'key':'iifname'}},'tailscale0'),match(payload('tcp','dport'),{'set':[22,6768]}))]
        if GATEWAY_ENABLED and EDGE_LAN:
            base.append(rule(match(payload('ip','saddr'),EDGE_LAN),match(payload('tcp','dport'),{'range':list(PREVIEW_PORTS)})))
    else:raise ValueError('Invalid firewall role.')
    required={signature(x) for x in base}
    return required,required|{signature(dhcp6)}

def violations(data,role):
    table_name=table(role);errors=[]
    chains=[x['chain'] for x in data.get('nftables',[]) if 'chain' in x and x['chain'].get('table')==table_name]
    for name,policy in [('input','drop'),('forward','drop'),('output','accept')]:
        cs=[x for x in chains if x['name']==name]
        if len(cs)!=1 or any(cs[0].get(k)!=v for k,v in {'family':'inet','type':'filter','hook':name,'prio':10,'policy':policy}.items()):errors.append('Unexpected '+name+' base chain configuration')
    rules=[x['rule'] for x in data.get('nftables',[]) if 'rule' in x and x['rule'].get('table')==table_name]
    if any(x.get('chain')!='input' for x in rules):errors.append('Unexpected rules outside OS input chain')
    found={signature(x.get('expr',[])) for x in rules if x.get('chain')=='input'}
    required,allowed=expectations(role)
    if required-found:errors.append(str(len(required-found))+' required OS rules absent')
    if found-allowed:errors.append(str(len(found-allowed))+' unexpected OS rules present; inspect instead of accepting automatically')
    return errors
