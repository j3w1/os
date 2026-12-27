"""Read-only Tailscale path observations and bounded, explicit diagnostics."""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import re

from ce_core import DEV_LAN, PUBLIC_IPV4, TAILSCALE_UDP, WORKSTATIONS, capture, inspectable
from ce_dev.style import echo
from ce_firewall import table, violations

def expected_ingress():
    if PUBLIC_IPV4:
        return f'{PUBLIC_IPV4}:{TAILSCALE_UDP}/udp -> {DEV_LAN}:{TAILSCALE_UDP}/udp'
    return 'none (no public IPv4 configured)'


INGRESS = expected_ingress()


def restricted_context():
    try:
        return 'NoNewPrivs:\t1' in pathlib.Path('/proc/self/status').read_text()
    except OSError:
        return False


def peer_path(peer):
    if not peer.get('Online'):
        path = 'offline'
    elif not peer.get('Active'):
        path = 'idle'
    elif peer.get('CurAddr'):
        path = 'direct'
    elif peer.get('PeerRelay'):
        path = 'peer-relay'
    elif peer.get('Relay'):
        path = 'relay'
    else:
        path = 'unknown'
    return {'online': bool(peer.get('Online')), 'active': bool(peer.get('Active')),
            'path': path, 'endpoint': peer.get('CurAddr') or None,
            'relay': peer.get('Relay') or None,
            'peer_relay': peer.get('PeerRelay') or None,
            'ips': peer.get('TailscaleIPs') or [], 'os': peer.get('OS') or ''}


def structured_status(raw):
    """One complete JSON object, allowing only the CLI's explicit warning prefix."""
    start = re.search(r'(?m)^[ \t]*\{', raw)
    if not start:
        raise ValueError('Tailscale returned no structured status.')
    prefix = raw[:start.start()].strip()
    diagnostics = prefix.splitlines() if prefix else []
    if len(prefix) > 4096 or any(not line.startswith(('Warning:', '# Warning:')) for line in diagnostics):
        raise ValueError('Unexpected diagnostics before Tailscale status JSON.')
    data = json.loads(raw[start.start():])
    if not isinstance(data, dict) or not isinstance(data.get('BackendState'), str):
        raise ValueError('Tailscale status has no backend state.')
    return data, diagnostics


def parse_status(raw):
    data, diagnostics = structured_status(raw)
    if not isinstance(data.get('Self') or {}, dict) or not isinstance(data.get('Health') or [], list):
        raise ValueError('Tailscale status has malformed self/health data.')
    peer_map = data.get('Peer') or {}
    if not isinstance(peer_map, dict):
        raise ValueError('Tailscale status has an invalid peer map.')
    peers = {}
    for peer in peer_map.values():
        if not isinstance(peer, dict):
            continue
        name = (peer.get('HostName') or '').split('.')[0].lower()
        if name:
            peers[name] = peer_path(peer)
    return {'backend_state': data.get('BackendState', 'unknown'),
            'self_ips': (data.get('Self') or {}).get('TailscaleIPs') or [],
            'peers': peers, 'health': data.get('Health') or [], 'diagnostics': diagnostics,
            'version_mismatch': any('client version' in line and 'tailscaled server version' in line
                                    for line in diagnostics)}


def listener():
    if restricted_context():
        return {'status': 'NOT_TESTED', 'detail': 'Listener not inspected from a restricted context'}
    rc, out = capture(['ss', '-H', '-lunp'], timeout=10)
    if not inspectable(rc, out):
        return {'status': 'NOT_TESTED', 'detail': 'UDP sockets cannot be inspected'}
    if rc:
        return {'status': 'NOT_TESTED', 'detail': 'ss failed'}
    matches = [line for line in out.splitlines() if re.search(r':41641\b', line)]
    if any('tailscaled' in line for line in matches):
        return {'status': 'PASS', 'detail': 'tailscaled owns UDP/41641'}
    if matches:
        return {'status': 'NOT_TESTED', 'detail': 'UDP/41641 is bound; process owner is not visible'}
    return {'status': 'FAIL', 'detail': 'No UDP/41641 listener'}


def firewall():
    if restricted_context():
        return {'status': 'NOT_TESTED', 'detail': 'OS firewall not inspected from a restricted context'}
    nft = ['nft', '-j', 'list', 'table', 'inet', table('dev')]
    # Root runs it directly: sudo refuses under NoNewPrivileges even for root (dev.host.check).
    rc, out = capture(nft if os.geteuid() == 0 else ['sudo', '-n', *nft], timeout=10)
    if not inspectable(rc, out):
        return {'status': 'NOT_TESTED', 'detail': 'OS firewall cannot be inspected'}
    try:
        errors = violations(json.loads(out), 'dev') if rc == 0 else ['nft inspection failed']
    except (ValueError, TypeError, KeyError):
        errors = ['OS firewall JSON cannot be parsed']
    return {'status': 'FAIL' if errors else 'PASS',
            'detail': '; '.join(errors) if errors else 'OS input policy permits UDP/41641'}


def parse_netcheck(raw):
    # tailscale emits a format warning and may emit portmap logs before JSON.
    for match in re.finditer(r'(?m)^\{', raw):
        try:
            data = json.loads(raw[match.start():])
        except ValueError:
            continue
        if isinstance(data, dict) and isinstance(data.get('UDP'), bool):
            return {'status': 'PASS', 'udp': data['UDP'],
                    'ipv4': data.get('IPv4'), 'global_v4': data.get('GlobalV4'),
                    'mapping_varies': data.get('MappingVariesByDestIP'),
                    'preferred_derp': data.get('PreferredDERP')}
    raise ValueError('Tailscale netcheck JSON was not inspectable')


def status(probe=False):
    rc, out = capture(['tailscale', 'status', '--json'], timeout=15)
    try:
        result = parse_status(out) if rc == 0 else None
    except (ValueError, TypeError):
        result = None
    if result is None:
        result = {'backend_state': 'NOT_TESTED' if restricted_context() or not inspectable(rc, out) else 'ERROR',
                  'self_ips': [], 'peers': {}}
    result['expected_external_ingress'] = expected_ingress()
    result['udm_configuration'] = 'NOT_TESTED'
    result['listener'] = listener()
    result['firewall'] = firewall()
    if probe:
        rc, out = capture(['tailscale', 'netcheck', '--format=json'], timeout=30)
        try:
            result['netcheck'] = parse_netcheck(out) if rc == 0 else {'status': 'NOT_TESTED'}
        except ValueError:
            result['netcheck'] = {'status': 'NOT_TESTED'}
        result['workstation_pings'] = {}
        probed = False
        for workstation in WORKSTATIONS:
            peer = result['peers'].get(workstation.lower())
            if not peer or not peer['online']:
                result['workstation_pings'][workstation] = {
                    'status': 'NOT_TESTED', 'detail': 'offline or not present in the tailnet observation'}
                continue
            rc, out = capture(['tailscale', 'ping', '--c=3', '--until-direct=false',
                               '--timeout=5s', (peer['ips'] or [workstation])[0]], timeout=20)
            rtts = re.findall(r'\bin\s+([0-9]+(?:\.[0-9]+)?)\s*ms\b', out, re.I)
            result['workstation_pings'][workstation] = {
                'status': 'PASS' if rc == 0 else 'NOT_TESTED',
                'rtt_ms': float(rtts[-1]) if rtts else None, 'output': out[-1200:]}
            if workstation == WORKSTATIONS[0]:
                # Existing readers may still consume this legacy field.
                result['workstation_ping'] = result['workstation_pings'][workstation]
            probed = True
        if probed:
            # Ping can wake an idle peer or cause a DERP → direct transition.
            rc, out = capture(['tailscale', 'status', '--json'], timeout=15)
            if rc == 0:
                try:
                    refreshed = parse_status(out)
                    result['peers'] = refreshed['peers']
                except (ValueError, TypeError):
                    pass
    return result


def main(argv=None):
    ap = argparse.ArgumentParser(prog='omctl link status')
    ap.add_argument('--json', action='store_true')
    ap.add_argument('--probe', action='store_true')
    args = ap.parse_args(argv)
    result = status(args.probe)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        echo('TAILSCALE ' + result['backend_state'])
        for diagnostic in result.get('diagnostics', []):
            echo('  ' + diagnostic)
        for name, peer in sorted(result['peers'].items()):
            echo(f"  {name}: {peer['path']} {peer['endpoint'] or peer['relay'] or ''}".rstrip())
        for key in ('listener', 'firewall'):
            echo(f"  {key}: {result[key]['status']} {result[key]['detail']}")
        echo('  Expected external ingress: ' + expected_ingress())
        echo('  router configuration: NOT_TESTED externally')
        if args.probe:
            print('  Netcheck: ' + json.dumps(result.get('netcheck', {})))
            for workstation, observed in result.get('workstation_pings', {}).items():
                echo('  ' + workstation + ' ping: ' + observed.get('output', observed.get('detail', 'NOT_TESTED')))
    return 2 if result['backend_state'] == 'ERROR' else 1 if result['backend_state'] == 'NOT_TESTED' else 0
