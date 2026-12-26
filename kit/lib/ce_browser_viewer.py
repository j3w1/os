"""`omctl host browser viewer ACTION`: the private viewer's Tailscale Serve mapping (docs/site/BROWSER-UI.md).

The OM Browser controller serves its private UI on /run/ce-browser-api/ui.sock (root, 0600). The settings' `names`
choose how Tailscale Serve publishes it to the owner's tailnet devices, on one port:

- Serve mode (no name): Serve terminates HTTPS for the machine's ts.net name and proxies to that socket, setting
  Tailscale-User-Login on every request (`tailscale serve --bg --https=PORT unix:/run/ce-browser-api/ui.sock`).
- Name mode: Serve forwards TCP with a PROXY v2 header to the instance's loopback listener.
  The terminator serves the configured viewer name using the certificate signed through ce-edge.

Enable checks the certificate and the listener before adding the forward, verifies any
mapping change and writes settings last. Disable removes only this viewer's mapping.
Renew checks the private certificate and reorders when it is due, missing, invalid or forced.
Serve mode uses Tailscale HTTPS certificates. Funnel and conflicts are refused in either mode.
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import datetime as dt
import json
import os
import pathlib
import re
import secrets
import selectors
import shutil
import signal
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import time
import unicodedata

import ce_browser_certs as certs
import ce_browser_instances as instances
from ce_browser_ui import settings as ui_settings
from ce_browser_ui import web as ui_web
from ce_core import (DEV_HOST, DOMAIN, EDGE_SSH, HOME, OWNER, VAR, VIEWER_NAME, VIEWER_TLS_ADDRESS,
                     VIEWER_TLS_DIR, atomic, capture, edge_reply, edge_request, lock, require_host)
from ce_dev.model import Refused
from ce_dev.style import echo
from ce_network import query
from ce_redact import ANSI, sanitize

ACTIONS = ('status', 'enable', 'disable', 'renew')
#: The kit's other machines (ce_core.HOSTS): the owner's untagged nodes dev can reach, refused as clients (FINALB-4).
PEERS = ui_settings.KIT_PEERS
MUTATING = ('enable', 'disable', 'renew')
SOCKET = '/run/ce-browser-api/ui.sock'
TARGET = 'unix:' + SOCKET
#: Name mode's mapping (C4): raw TCP to the TLS terminator, behind a PROXY v2 header that carries the device's address.
FORWARD = VIEWER_TLS_ADDRESS[0] + ':' + str(VIEWER_TLS_ADDRESS[1])
PROXY_PROTOCOL = 2
FORWARD_HANDLER = {'TCPForward': FORWARD, 'ProxyProtocol': PROXY_PROTOCOL}
TAILSCALE = 'tailscale'
SYSTEMCTL = 'systemctl'
OPENSSL = 'openssl'
CA_FILE = '/etc/ssl/certs/ca-certificates.crt'
#: The terminator (its socket starts the service) and the daily renewal (C5); setup installs them, only name mode's
#: enable turns them on.
TERMINATOR = ('ce-browser-tls.socket', 'ce-browser-tls.service')
DOOR_SOCKET = 'gateway-door.socket'
RENEWAL = ('ce-browser-tls-renew.timer', 'ce-browser-tls-renew.service')
#: The certificate store (ce_browser_certs), and in it a chain ce-edge issued that is not installed yet.
STORE = VIEWER_TLS_DIR
#: Optional direct certificate target directory (for ce-edge door: /etc/ce-edge/certs/<name>/); None keeps STORE.
CERT_TARGET_ROOT = pathlib.Path('/etc/ce-edge/certs')
CERT_TARGET: pathlib.Path | None = None
PENDING = '.pending'
#: Root-only temporary folders for keys being made; tests point it at themselves.
WORK = pathlib.Path('/run')
#: What the last enable or renew found, without a key: what `status` shows to an account that cannot read the store.
RECORD = VAR / 'browser-viewer-tls.json'
#: One enable, disable or renew at a time: the timer's renew and the owner's enable must never both order.
LOCK = '/run/ce-browser-viewer.lock'
#: Public resolvers asked about the private name: it must resolve only to this machine's tailnet addresses.
RESOLVERS = ('8.8.8.8', '1.1.1.1')
#: The dev -> ce-edge signing call: its time limit and what it may answer.
SIGN_TIMEOUT = 7300
SIGN_OUT_MAX = 64 * 1024
SIGN_ERR_KEEP = 4096
MESSAGE_MAX = 1600
# Never relay raw gateway diagnostics.
SECRET_FIELD = re.compile(r'''(?ix)(?<![\w.-])(["']?(?:ApiKey|ApiUser|NAMECHEAP_API_KEY|NAMECHEAP_API_USER|password|token|secret)["']?[ \t]*[:=][ \t]*)
    (?:"(?:[^"\\]|\\.)*(?:"|$)|'(?:[^'\\]|\\.)*(?:'|$)|[^\s&\#"',;}\]]*)''')
#: A certificate expiring this close has missed its renewals: status flags it.
WARN_DAYS = 14
ENABLE = 'sudo omctl host browser viewer enable apply'
DISABLE = 'sudo omctl host browser viewer disable apply'
RENEW = 'sudo omctl host browser viewer renew apply'
SSH_GUIDE = 'the protected gateway configuration in /etc/ce-edge/client.conf'
RENEW_JOURNAL = 'journalctl -u ce-browser-tls-renew.service'
CERTS_GUIDANCE = ('The tailnet has no HTTPS certificate domains. In the Tailscale admin console, open DNS and enable '
                  'HTTPS Certificates (this publishes the machine names that get certificates in public Certificate '
                  'Transparency logs), then run: ' + ENABLE)


def target():
    return TARGET


def forward():
    return FORWARD


def forward_handler():
    return {'TCPForward': forward(), 'ProxyProtocol': PROXY_PROTOCOL}


def terminator():
    return TERMINATOR


def door_mode(settings_doc=None) -> bool:
    """True when gateway-door.socket serves the page (names and cert_target are configured)."""
    if settings_doc is not None and not ui_settings.names(settings_doc):
        return False
    if CERT_TARGET is not None:
        return True
    return isinstance(settings_doc, dict) and bool(settings_doc.get('cert_target'))


def observed_units(settings_doc=None):
    if door_mode(settings_doc):
        return (DOOR_SOCKET, *RENEWAL)
    return TERMINATOR + RENEWAL


def settings_path():
    return ui_settings.path_for(instances.current())


def record_path():
    return RECORD


def private_label(name=None):
    return certs.name_label(name or VIEWER_NAME)


def needs_forward(m):
    return bool(m['names'])


def needs_dns(m):
    return needs_forward(m) and m['mapping']['form'] != 'forward'


def stoppable_units():
    return TERMINATOR + RENEWAL[:1]


def stop_viewer_units():
    return stop_units(stoppable_units())


def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def safe_message(value, limit=MESSAGE_MAX) -> str:
    """Redact before bounding, remove terminal controls, and keep one printable line for records and diagnostics."""
    text = ANSI.sub('', str(value))
    text = ''.join(c for c in text if c in '\n\r\t' or not unicodedata.category(c).startswith('C'))
    text = SECRET_FIELD.sub(r'\1[REDACTED]', text)
    text = sanitize(text)[0]
    return ' '.join(text.split())[:limit]


# ---------- reading Tailscale ----------

def tailscale_json(*args) -> dict:
    rc, out = capture([TAILSCALE, *args], timeout=30, stdin=subprocess.DEVNULL)
    if rc != 0:
        raise ValueError('tailscale ' + ' '.join(args) + ' failed: ' + ((out.splitlines() or ['no message'])[-1][:200]))
    start = out.find('{')
    try:
        doc = json.loads(out[start:]) if start >= 0 else None
    except ValueError:
        doc = None
    if not isinstance(doc, dict):
        raise ValueError('tailscale ' + ' '.join(args) + ' did not answer with JSON')
    return doc


def operator_user():
    """Tailscale's operator user (OperatorUser in tailscale debug prefs, which tailscaled answers without root): '' when
    none, None when it cannot be read. Only that field is taken; nothing else of the prefs is kept or shown. An operator
    may change Tailscale Serve, so any process running as it could forward raw connections to the UI's socket and falsify
    who they come from (DELTA2B-5)."""
    try:
        value = tailscale_json('debug', 'prefs').get('OperatorUser') or ''
    except ValueError:
        return None
    return value if isinstance(value, str) else None


def node_facts(status) -> dict:
    """This machine's DNS name, login, tailnet addresses and the tailnet's certificate domains, from tailscale status
    --json."""
    me = status.get('Self') or {}
    host = (me.get('DNSName') or '').rstrip('.').lower()
    user = (status.get('User') or {}).get(str(me.get('UserID'))) or {}
    domains = [d.lower().rstrip('.') for d in (status.get('CertDomains') or []) if isinstance(d, str)]
    ips = [ui_settings.address(v) for v in (me.get('TailscaleIPs') or [])]
    return {'host': host or None, 'login': user.get('LoginName') or None, 'cert_domains': domains,
            'https': bool(host) and host in domains, 'addresses': [str(ip) for ip in ips if ip is not None],
            'peers': {name: ui_settings.peer_ips(status, name) for name in PEERS}}


def own_addresses(m) -> list:
    """This machine's tailnet addresses and loopback, which the UI refuses as clients (FINALB-4)."""
    return m['node']['addresses'] + [a for a in ui_settings.LOOPBACK if a not in m['node']['addresses']]


# ---------- our mapping, in its two forms ----------

def https_ours(serve, host, port) -> bool:
    """Serve mode: the root path of host:port proxies to the UI's socket."""
    handler = (((serve.get('Web') or {}).get(host + ':' + str(port)) or {}).get('Handlers') or {}).get('/') or {}
    return handler.get('Proxy') == target()


def forward_ours(serve, host, port) -> bool:
    """Name mode: the port forwards raw TCP to the terminator with PROXY v2, and serves no web for host:port."""
    return ((serve.get('TCP') or {}).get(str(port)) == forward_handler()
            and host + ':' + str(port) not in (serve.get('Web') or {}))


def form_on(serve, host, port):
    """'https' (Serve mode), 'forward' (name mode) or None: how our mapping is on this port."""
    if https_ours(serve, host, port):
        return 'https'
    if forward_ours(serve, host, port):
        return 'forward'
    return None


def ours(serve, host, port, form=None) -> bool:
    found = form_on(serve, host, port)
    return found is not None and form in (None, found)


def our_ports(serve, host) -> list:
    """Every port that carries our mapping, in either form (normally one)."""
    out = set()
    for hostport, web in (serve.get('Web') or {}).items():
        name, _, port = hostport.rpartition(':')
        if name == host and ((web or {}).get('Handlers') or {}).get('/', {}).get('Proxy') == target() and port.isdigit():
            out.add(int(port))
    for port in (serve.get('TCP') or {}):
        if str(port).isdigit() and forward_ours(serve, host, int(port)):
            out.add(int(port))
    return sorted(out)


def without_ours(serve, host, port) -> dict:
    """The serve configuration with our one mapping (either form) taken out: what must never change."""
    rest = copy.deepcopy(serve)
    hostport = host + ':' + str(port)
    web = (rest.get('Web') or {}).get(hostport)
    if web and https_ours(serve, host, port):
        web['Handlers'].pop('/', None)
        if not web['Handlers']:
            del rest['Web'][hostport]
            tcp = (rest.get('TCP') or {}).get(str(port))
            if tcp == {'HTTPS': True}:
                del rest['TCP'][str(port)]
    elif forward_ours(serve, host, port):
        del rest['TCP'][str(port)]
    for key in ('Web', 'TCP', 'AllowFunnel'):
        if key in rest and not rest[key]:
            del rest[key]
    return rest


def without_all_ours(serve, host, ports) -> dict:
    """The serve configuration without any mapping of the viewer, an earlier port's during a move included."""
    for port in ports:
        serve = without_ours(serve, host, port)
    return serve


def conflicts(serve, host, port) -> list:
    """Why our mapping cannot go on this port: anything else on it, or Funnel."""
    out = []
    hostport = host + ':' + str(port)
    tcp = (serve.get('TCP') or {}).get(str(port)) or {}
    if not forward_ours(serve, host, port) and (tcp.get('TCPForward') or tcp.get('TerminateTLS')
                                                or (tcp and not tcp.get('HTTPS'))):
        out.append('port ' + str(port) + ' already forwards TCP')
    handlers = ((serve.get('Web') or {}).get(hostport) or {}).get('Handlers') or {}
    for path, handler in sorted(handlers.items()):
        if path == '/' and handler.get('Proxy') == target():
            continue
        out.append('port ' + str(port) + ' already serves ' + path + (' (' + str(handler.get('Proxy')) + ')'
                                                                   if handler.get('Proxy') else ''))
    if (serve.get('AllowFunnel') or {}).get(hostport):
        out.append('Funnel is on for ' + hostport + ' (the viewer is never public)')
    if serve.get('Foreground'):
        out.append('a foreground tailscale serve session is running')
    return out


def describe_form(form) -> str:
    return {'https': 'Serve mode, HTTPS to ' + target(),
            'forward': 'name mode, TCP to the terminator at ' + forward() + ' with PROXY v2'}[form]


# ---------- units, certificates, DNS ----------

def unit_state(unit) -> dict:
    """What systemd says of a unit (systemctl show, which needs no root): enabled, active, and a service's last
    result. known is False when systemctl did not answer."""
    rc, out = capture([SYSTEMCTL, 'show', unit, '--property=LoadState,UnitFileState,ActiveState,Result'],
                      stdin=subprocess.DEVNULL)
    props = dict(line.split('=', 1) for line in out.splitlines() if '=' in line) if rc == 0 else {}
    return {'known': rc == 0, 'loaded': props.get('LoadState') == 'loaded',
            'enabled': props.get('UnitFileState') == 'enabled', 'active': props.get('ActiveState') == 'active',
            'result': props.get('Result') or None}


def unit_on(state) -> bool:
    return bool(state.get('enabled') or state.get('active'))


def name_label(name) -> str:
    """The Namecheap host of the private name under the domain."""
    return name[:-len('.' + DOMAIN)] if name.endswith('.' + DOMAIN) else name


def read_record() -> dict:
    try:
        doc = json.loads(record_path().read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(doc, dict):
        return {}
    for key in ('renewal', 'enable'):
        if isinstance(doc.get(key), dict) and 'message' in doc[key]:
            doc[key]['message'] = safe_message(doc[key]['message'])
    return doc


def write_record(**changes) -> None:
    """Merge into the record: public facts only (names, dates, outcomes), never a key or a credential."""
    doc = read_record()
    doc.update(changes, schema_version=1)
    for key in ('renewal', 'enable'):
        if isinstance(doc.get(key), dict) and 'message' in doc[key]:
            doc[key] = dict(doc[key], message=safe_message(doc[key]['message']))
    atomic(record_path(), json.dumps(doc, indent=2, sort_keys=True) + '\n', 0o644)


def recorded_certificates():
    return {label: entry for label, entry in (read_record().get('certificates') or {}).items()
            if isinstance(entry, dict)}


def shared_renewal():
    renewal = read_record().get('renewal')
    return renewal if isinstance(renewal, dict) else None


def store_readable(path=None) -> bool:
    try:
        os.listdir(STORE if path is None else path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


def certificate_state(chain, name, moment=None) -> dict:
    """The state of a chain file for `name`: valid, due (a third of its lifetime or less left), or invalid (unreadable,
    not for the name, expired), with its expiry."""
    info = certs.describe(chain, now=moment or now())
    if info is None:
        return {'state': 'invalid', 'reason': 'openssl cannot read it'}
    out = {'not_after': info['not_after'], 'days_left': info['days_left'], 'lifetime_days': info['lifetime_days']}
    if info['names'] != [name] or not info.get('dns_only', True):
        out.update(state='invalid', reason='it is not for ' + name)
    elif info['days_left'] < 0:
        out.update(state='invalid', reason='it expired')
    elif info['days_left'] * 3 <= info['lifetime_days']:
        out.update(state='due')
    else:
        out.update(state='valid')
    return out


def recorded_state(entry, name) -> dict:
    """A certificate's state from the record (status without sudo): the expiry an earlier root run read."""
    try:
        end = dt.datetime.fromisoformat(entry['not_after'])
        lifetime = int(entry['lifetime_days'])
    except (KeyError, TypeError, ValueError):
        return {'state': 'unknown', 'reason': 'the certificate store is readable only with sudo'}
    left = (end - now()).days
    state = 'invalid' if left < 0 or entry.get('host') != name else 'due' if left * 3 <= lifetime else 'valid'
    out = {'state': state, 'not_after': entry['not_after'], 'days_left': left, 'lifetime_days': lifetime,
           'source': 'recorded ' + str(entry.get('at') or '')}
    if state == 'invalid':
        out['reason'] = 'it expired' if left < 0 else 'it is not for ' + name
    return out


def resolved_cert_target(name: str, settings_doc=None) -> pathlib.Path | None:
    """Return validated /etc/ce-edge/certs/<name> if configured via CERT_TARGET or settings, else None (keep STORE)."""
    raw = CERT_TARGET
    if raw is None:
        doc = settings_doc if isinstance(settings_doc, dict) else read_settings()[0]
        raw = doc.get('cert_target') if isinstance(doc, dict) else None
    if raw is None:
        return None
    target, expected = pathlib.Path(raw), CERT_TARGET_ROOT / name
    if not target.is_absolute() or '..' in target.parts or target != expected:
        raise ValueError(f'cert_target for {name} must be {expected}')
    return target


def current_pair(name: str, settings_doc=None) -> dict | None:
    """Return the active installed certificate pair for `name` (cert_target when configured, else STORE)."""
    target_dir = resolved_cert_target(name, settings_doc)
    return certs.pair_current(target_dir) if target_dir is not None else certs.current(private_label(name), root=STORE)


def certificate_states(names, *, settings_doc=None) -> dict:
    """The private certificate, from the store (or configured direct target) or the last protected readback."""
    if not names:
        return {}
    name = names[0]
    label = private_label(name)
    target_dir = resolved_cert_target(name, settings_doc)
    target_key = str(target_dir) if target_dir is not None else None
    readable = store_readable(target_dir or STORE)
    if readable:
        current = current_pair(name, settings_doc)
        state = certificate_state(current['chain'], name) if current else {'state': 'missing'}
        if take_pending(name) is not None:
            state['pending'] = True
    else:
        recorded = recorded_certificates().get(label)
        recorded_target = recorded.get('cert_target') if isinstance(recorded, dict) else None
        state = (recorded_state(recorded, name) if recorded and recorded_target == target_key else
                 {'state': 'unknown', 'reason': 'the certificate store is readable only with sudo'})
    return {label: dict(state, host=name)}


def answer_values(row) -> list:
    """The A and AAAA values of a dig answer section (CNAME lines are followed, not counted)."""
    out = []
    for line in row.get('answer') or []:
        fields = line.split()
        if len(fields) >= 5 and fields[3] in ('A', 'AAAA'):
            ip = ui_settings.address(fields[4])
            out.append(str(ip) if ip is not None else fields[4])
    return out


def dns_states(names, addresses) -> dict:
    """{name: {resolver: {'state', 'answers', 'status'}}}: tailnet (only this machine's tailnet addresses), public (any
    other address), absent (no address), or unknown (the resolver failed: never counted as fine)."""
    out = {}
    for name in names:
        out[name] = {}
        for server in RESOLVERS:
            rows = [query(server, name, rtype) for rtype in ('A', 'AAAA')]
            failed = [r for r in rows if r.get('exit_code') != 0 or r.get('status') not in ('NOERROR', 'NXDOMAIN')]
            answers = [a for r in rows for a in answer_values(r)]
            if any(a not in addresses for a in answers):
                state = 'public'
            elif failed:
                state = 'unknown'
            elif not answers:
                state = 'absent'
            elif all(a in addresses for a in answers):
                state = 'tailnet'
            else:
                state = 'public'
            out[name][server] = {'state': state, 'answers': answers,
                                 'status': ', '.join(sorted({str(r.get('status')) for r in rows}))}
    return out


def dns_step(name, addresses) -> str:
    ipv4 = next((a for a in addresses if '.' in a), "<this machine's tailnet IPv4>")
    return ('set A ' + name_label(name) + ' → ' + ipv4
            + ' in Namecheap Advanced DNS, outside your maintenance window')


def dns_refusal(m) -> str | None:
    """Every resolver that answered must give only our tailnet addresses, and at least one must answer."""
    for name in m['names']:
        rows = (m['dns'] or {}).get(name) or {}
        wrong = [server + ' → ' + (', '.join(row['answers']) or 'no address') for server, row in rows.items()
                 if row['state'] in ('public', 'absent')]
        if wrong:
            return (name + ' must resolve only to this machine\'s tailnet addresses; public DNS answers '
                    + '; '.join(wrong) + '. Owner step: ' + dns_step(name, m['node']['addresses'])
                    + '; the old wildcard or absent answer may remain until its TTL expires. Try again afterwards. '
                    'Nothing was changed. ' + serve_recovery(m))
        if not any(row['state'] == 'tailnet' for row in rows.values()):
            return (name + '\'s public DNS is unknown: no resolver could confirm this machine\'s tailnet addresses. '
                    'Try again when the resolvers can answer. Owner step if an answer is public or absent: '
                    + dns_step(name, m['node']['addresses']) + '. Nothing was changed. ' + serve_recovery(m))
    return None


def serve_recovery(m, restore_name=False) -> str:
    text = 'To return to Serve mode, remove names from ' + m['settings_path'] + ', then run ' + ENABLE + '.'
    if restore_name:
        text += ' Then add names and run ' + ENABLE + ' again.'
    return text


# ---------- the model ----------

def read_settings():
    """(settings or None, state): 'absent', 'valid', 'earlier' (an earlier enable's file, without refused_peers: the
    UI refuses every request with it, and enable adds them) or the reason it is not usable."""
    try:
        return ui_settings.read(settings_path(), instances.current()), 'valid'
    except ui_settings.Invalid as e:
        if not settings_path().exists() and not settings_path().is_symlink():
            return None, 'absent'
        try:
            return ui_settings.read_earlier(settings_path()), 'earlier'
        except ui_settings.Invalid:
            return None, str(e)


def model(dns=False) -> dict:
    status = tailscale_json('status', '--json')
    serve = tailscale_json('serve', 'status', '--json')
    node = node_facts(status)
    current, state = read_settings()
    port = (current or {}).get('port') or instances.current().viewer_port
    host = node['host'] or ''
    present = our_ports(serve, host)
    names = ui_settings.names(current)
    origin = ui_settings.origin_for(host, port) if host else None
    m = {'node': node, 'operator': operator_user(), 'settings': current, 'settings_state': state,
         'settings_path': str(settings_path()),
         'port': port, 'origin': origin,
         'mode': 'name' if names else 'serve', 'names': names,
         'origins': ui_settings.origins(dict(current or {}, origin=origin)),
         'mapping': {'target': target(), 'forward': forward(), 'ports': present, 'enabled': port in present,
                     'form': form_on(serve, host, port) if host else None,
                     'forms': {str(p): form_on(serve, host, p) for p in present}},
         'conflicts': conflicts(serve, host, port) if host else ['this machine has no tailnet DNS name'],
         'other_mappings': without_all_ours(serve, host, present) if host else serve,
         'certificates': certificate_states(names, settings_doc=current),
         'door': door_mode(current),
         'units': {unit: unit_state(unit) for unit in observed_units(current)},
         'renewal': shared_renewal(),
         'enable': read_record().get('enable'),
         'dns': dns_states(names, node['addresses']) if dns and names else None}
    m['attention'] = attention(m)
    return m


def enable_needs_finish(m) -> bool:
    """An enable's historical failure is relevant only while its settings, mapping or units still need finishing."""
    if m.get('door'):
        return False
    if not m['node']['host']:
        return True
    try:
        _, changes = settings_for(m)
    except Refused:
        return True
    if changes or m['mapping']['form'] != ('forward' if needs_forward(m) else 'https'):
        return True
    wanted = needs_forward(m)
    units = [m['units'][u] for u in (terminator()[:1] + RENEWAL[:1] if wanted else terminator() + RENEWAL[:1])]
    return any(not u['known'] or (not (u['enabled'] and u['active']) if wanted else unit_on(u)) for u in units)


def attention(m) -> list:
    out = []
    enabled = m.get('enable') or {}
    # Records from the earlier 4.4.8 candidate did not carry a mode. Its fixed report still names the mapping.
    failed_mode = enabled.get('mode') or ('name' if str(enabled.get('message', '')).startswith((
        'The mapping already changed to name mode', 'The mapping is already on in name mode')) else m['mode'])
    if (enabled.get('ok') is False and m['mapping']['ports']
            and failed_mode == m['mode'] and enable_needs_finish(m)):
        out.append('the last enable failed: ' + safe_message(enabled.get('message', '')))
    if m['settings_state'] == 'earlier':
        out.append('the settings were written by an earlier enable and do not name the kit\'s other machines '
                   '(refused_peers): the UI refuses every request until you run ' + ENABLE)
    elif m['settings_state'] not in ('valid', 'absent'):
        out.append('the settings are not usable: ' + m['settings_state'])
    if m['operator'] is None:
        out.append('Tailscale\'s operator setting could not be read (tailscale debug prefs): make sure it names no '
                   'user')
    elif m['operator']:
        # Keep the exact warning text. Split the adjective to avoid a false host-name match.
        out.append('Tailscale names an operator user (' + m['operator'] + '): any process running as it can change '
                   'Tailscale Serve and forward raw connections to the UI with a forg' 'ed owner identity; run sudo '
                   'tailscale set --operator= to remove it')
    peers = (m['settings'] or {}).get('refused_peers') or {}
    refresh = 'update ' + m['settings_path'] if m.get('door') else 'run ' + ENABLE
    for name, found in m['node']['peers'].items():
        unrecorded = [a for a in found if a not in peers.get(name, [])]
        if m['settings_state'] == 'valid' and name not in peers:
            out.append(name + ' is not named in refused_peers: the UI refuses every request until you '
                       + ('update ' + m['settings_path'] if m.get('door') else 'run ' + ENABLE))
        elif m['settings_state'] == 'valid' and unrecorded:
            out.append(name + ' has address(es) ' + ', '.join(unrecorded) + ' not recorded: tailscale whois still '
                       'names it for each request, and the recorded addresses are a second line; ' + refresh)
    missing = [a for a in own_addresses(m) if a not in ((m['settings'] or {}).get('self_addresses') or [])]
    if m['settings_state'] == 'valid' and missing:
        out.append('this machine\'s own address' + ('es ' if len(missing) > 1 else ' ') + ', '.join(missing)
                   + ' not recorded: tailscale whois still names it for each request, and the recorded addresses are '
                   'a second line; ' + refresh)
    if ui_settings.moving(m['settings']):
        out.append('the settings say port ' + str(m['port']) + ', but the viewer is still served at '
                   + m['settings']['origin'] + ': ' + (serve_recovery(m, restore_name=True) if m['names'] else
                                                       'run ' + ENABLE + ' to move it there'))
    if m['mapping']['ports'] and m['settings_state'] not in ('valid', 'earlier'):
        out.append('the mapping is on, but the UI refuses every request without valid settings')
    if m['mapping']['ports'] and not m['node']['https'] and not m['names']:
        out.append('the mapping is on, but the tailnet has no HTTPS certificate for this machine')
    if m['mapping']['ports'] and m['mapping']['ports'] != [m['port']]:
        out.append('the mapping is on port(s) ' + ', '.join(map(str, m['mapping']['ports'])) + ', the settings say '
                   + str(m['port']))
    settings = m['settings'] or {}
    if m['mapping']['enabled'] and m['origin'] and settings.get('origin') not in (None, m['origin']):
        out.append('the settings name origin ' + str(settings.get('origin')) + ', Tailscale serves ' + m['origin'])
    if m['mapping']['enabled'] and settings and not settings.get('owner_login'):
        out.append('no owner login is set: the UI refuses every request')
    if m['mapping']['enabled']:
        out += [c for c in m['conflicts'] if 'Funnel' in c or 'serves' in c]
    return out + name_attention(m)


def name_attention(m) -> list:
    """What name mode needs: the mapping in the form the settings ask for, the certificate, the terminator, the
    renewal and the private name's public DNS. Units left on in Serve mode are named too."""
    out = []
    form, names = m['mapping']['form'], m['names']
    door = bool(m.get('door'))
    if not m['node']['host']:
        out.append('this machine has no tailnet DNS name (is Tailscale up?)')
    if not door and names and form == 'https':
        out.append('the settings name ' + ', '.join(names) + ', but Tailscale Serve still serves the viewer itself '
                   '(Serve mode): run ' + ENABLE + ' to serve it through the terminator')
    if not door and not needs_forward(m) and form == 'forward':
        out.append('the settings name no private name, but Tailscale Serve forwards to the terminator (name mode): '
                   'run ' + ENABLE + ' to return to Serve mode')
    units = m['units']
    if door or form == 'forward':
        for cert in m['certificates'].values():
            what = "the private name's certificate (" + cert['host'] + ')'
            repair = 'run ' + RENEW
            if cert.get('pending'):
                out.append('a certificate ce-edge issued for ' + cert['host'] + ' waits to be installed: ' + repair
                           + ' (it orders nothing new)')
            if cert['state'] in ('missing', 'invalid'):
                out.append(what + ' is ' + ('missing' if cert['state'] == 'missing' else 'invalid: ' + cert['reason'])
                           + ': the ' + ('door' if door else 'terminator') + ' cannot serve it; ' + repair)
            elif cert['state'] in ('valid', 'due') and cert['days_left'] < WARN_DAYS:
                out.append(what + ' expires in ' + str(cert['days_left']) + ' days and was not renewed: ' + repair
                           + ' and read ' + RENEW_JOURNAL)
        # A systemctl that does not answer here (a sandbox without the system bus) proves nothing either way.
        entrance = DOOR_SOCKET if door else terminator()[0]
        socket_unit, timer = units[entrance], units[RENEWAL[0]]
        if socket_unit['known'] and not (socket_unit['enabled'] and socket_unit['active']):
            out.append(('the door (' + DOOR_SOCKET + ') is not enabled and running: the origin does not answer'
                        if door else 'the terminator (' + terminator()[0] + ') is not enabled and running: the origin '
                        'does not answer; run ' + ENABLE))
        if timer['known'] and not (timer['enabled'] and timer['active']):
            out.append('renewal is not scheduled (' + RENEWAL[0] + ' is not enabled and running)'
                       + ('' if door else ': run ' + ENABLE))
        if (m['renewal'] or {}).get('ok') is not False and units[RENEWAL[1]]['result'] not in (None, 'success'):
            out.append('the last run of ' + RENEWAL[1] + ' failed (' + str(units[RENEWAL[1]]['result']) + '): read '
                       + RENEW_JOURNAL)
    elif m['node']['host']:
        on = [unit for unit in stoppable_units() if unit in units and unit_on(units[unit])]
        if on:
            out.append(', '.join(on) + (' is' if len(on) == 1 else ' are') + ' on, but Tailscale Serve does not forward '
                       'to the terminator: ' + ('run ' + ENABLE + ', which stops them in Serve mode' if form == 'https'
                                                else 'run ' + DISABLE + ' to stop them'))
    renewal = m['renewal'] or {}
    if names and renewal.get('ok') is False:
        out.append('the last renewal (' + str(renewal.get('at')) + ') failed: ' + safe_message(renewal.get('message')))
    for name, rows in sorted((m['dns'] or {}).items()):
        wrong = [server + ' → ' + (', '.join(row['answers']) or 'no address') for server, row in rows.items()
                 if row['state'] in ('public', 'absent')]
        if wrong:
            out.append(name + ' must resolve only to this machine\'s tailnet address, and resolves ' + '; '.join(wrong)
                       + ': ' + dns_step(name, m['node']['addresses']))
        for server, row in rows.items():
            if row['state'] == 'unknown':
                out.append(name + '\'s public DNS could not be read through ' + server + ' (' + row['status'] + '): '
                           'unknown, not fine')
    return out


def render_certificate(cert) -> str:
    text = 'private name ' + cert['host'] + ': ' + cert['state']
    if cert.get('not_after'):
        text += ', until ' + cert['not_after'][:10] + ' (' + str(cert['days_left']) + ' days left)'
    if cert.get('reason'):
        text += ' (' + cert['reason'] + ')'
    if cert.get('source'):
        text += ' [' + cert['source'] + ']'
    if cert.get('pending'):
        text += '; an issued certificate waits to be installed'
    return text


def render_unit(unit, state) -> str:
    if not state['known']:
        return unit + ' unknown (systemctl did not answer here)'
    if not state['loaded']:
        return unit + ' not installed'
    return unit + ' ' + ('enabled' if state['enabled'] else 'disabled') + ', ' + ('active' if state['active']
                                                                                  else 'inactive')


def render(m) -> str:
    node, s = m['node'], m['settings'] or {}
    form = m['mapping']['form']
    if not node['host']:
        mapping = 'this machine has no tailnet DNS name (is Tailscale up?)'
    elif m['mapping']['enabled'] and form == 'forward':
        mapping = 'on: ' + ', '.join(m['origins']) + ' → tcp://' + forward() + ' (PROXY v2, the TLS terminator)'
    elif m['mapping']['enabled']:
        mapping = 'on: ' + m['origin'] + ' → ' + target()
    elif m['mapping']['ports'] and node['host']:
        # A port move enable has not made yet: the viewer is still served at its earlier port.
        mapping = ('on: ' + ', '.join(ui_settings.origin_for(node['host'], p) for p in m['mapping']['ports']) + ' → '
                   + ' and '.join(sorted({target() if f == 'https' else 'tcp://' + forward()
                                          for f in m['mapping']['forms'].values()}))
                   + ' (not yet on port ' + str(m['port']) + ')')
    else:
        mapping = 'off'
    renewal = m['renewal'] or {}
    lines = ['OM Browser VIEWER', '',
             '  Mode               ' + (('door mode: ' + ', '.join(m['names']) + ' (gateway-door.socket serves the private name)')
                                      if m.get('door') else
                                      'name mode: ' + ', '.join(m['names']) + ' (the TLS terminator serves the private name)'
                                      if m['names'] else 'name mode'
                                      if m['mode'] == 'name' else 'Serve mode (Tailscale Serve terminates HTTPS)'),
             '  Origins            ' + (', '.join(m['origins']) or '—'),
             '  Mapping            ' + mapping,
             '  HTTPS certificates ' + ('enabled (' + ', '.join(node['cert_domains']) + ')' if node['cert_domains']
                                       else 'not enabled for this tailnet')]
    if m['mode'] == 'name':
        lines.append('  Certificates       ' + ('; '.join(render_certificate(cert) for label, cert
                                                          in sorted(m['certificates'].items(), reverse=True)) or '—'))
    shown_entrance = (DOOR_SOCKET,) if m.get('door') else terminator()
    lines += [('  Door               ' if m.get('door') else '  Terminator         ')
              + '; '.join(render_unit(u, m['units'][u]) for u in shown_entrance),
              '  Renewal            ' + render_unit(RENEWAL[0], m['units'][RENEWAL[0]])
              + ('; last run ' + str(renewal.get('at')) + ': ' + ('ok' if renewal.get('ok') else 'failed')
                 if renewal else '')]
    for name, rows in sorted((m['dns'] or {}).items()):
        lines.append('  Public DNS         ' + name + ': ' + '; '.join(
            server + ' → ' + (', '.join(row['answers']) or row['status']) + ' (' + row['state'] + ')'
            for server, row in rows.items()))
    lines += ['  Settings           ' + m['settings_path'] + ' (' + m['settings_state'] + ')',
              '  Owner login        ' + str(s.get('owner_login') or '—'),
              '  Port               ' + str(m['port']),
              '  Frame ancestors    ' + (', '.join(s.get('frame_ancestors') or []) or 'none'),
              '  Own addresses      ' + (', '.join(s.get('self_addresses') or []) or 'none recorded')
              + ' (requests from this machine itself are refused)',
              '  Refused peers      ' + ('; '.join(name + ' ' + (', '.join(s.get('refused_peers', {}).get(name) or [])
                                                                or 'none recorded')
                                                    + ('' if node['peers'].get(name) else ' (not on the tailnet now)')
                                                    for name in PEERS) + ' (the kit\'s other machines, refused too)' if PEERS else 'none'),
              '  Tailscale operator ' + ('none' if m['operator'] == '' else m['operator'] or 'could not be read'),
              '  Other mappings     ' + ('none' if not m['other_mappings'] else 'present, never changed by this command')]
    for item in m['attention']:
        lines.append('  ! ' + item)
    return '\n'.join(lines)


# ---------- settings ----------

def settings_for(m) -> tuple:
    """(the settings enable writes, what changes): the owner's own choices kept, origin following the DNS name."""
    current = m['settings']
    if m['settings_state'] not in ('valid', 'absent', 'earlier'):
        raise Refused('The settings file is not usable (' + m['settings_state'] + '). Fix or remove '
                      + m['settings_path'] + ', then run enable again. Nothing was changed.')
    new = dict(current) if current else ui_settings.default(port=m['port'])
    changes = []
    if not new.get('owner_login'):
        if not m['node']['login']:
            raise Refused('This machine\'s Tailscale user has no login name (a tagged node?). Write owner_login into '
                          + m['settings_path'] + ' yourself, then run enable again. Nothing was changed.')
        new['owner_login'] = m['node']['login']
        changes.append('owner_login ' + new['owner_login'] + ' (this machine\'s Tailscale user)')
    if new.get('origin') != m['origin']:
        new['origin'] = m['origin']
        changes.append('origin ' + m['origin'])
    if not m['node']['addresses']:
        raise Refused('tailscale status --json names no address of this machine, so the UI could not tell a request '
                      'from this machine itself from the owner\'s. Nothing was changed.')
    added = [a for a in own_addresses(m) if a not in new['self_addresses']]
    if len(new['self_addresses']) + len(added) > ui_settings.MAX_ADDRESSES:
        raise Refused('self_addresses would hold more than ' + str(ui_settings.MAX_ADDRESSES) + ' addresses. Remove '
                      'the ones this machine no longer has from ' + m['settings_path'] + ', then run enable again. '
                      'Nothing was changed.')
    if added:
        # Kept, never dropped: an address the owner added, or an earlier one of this machine, stays refused.
        new['self_addresses'] = new['self_addresses'] + added
        changes.append('self_addresses + ' + ', '.join(added) + ' (this machine\'s own, refused as clients)')
    peers = dict(new['refused_peers'])
    for name in PEERS:
        recorded = peers.get(name, [])
        found = [a for a in m['node']['peers'][name] if a not in recorded]
        if len(recorded) + len(found) > ui_settings.MAX_ADDRESSES:
            raise Refused('refused_peers would hold more than ' + str(ui_settings.MAX_ADDRESSES) + ' addresses for '
                          + name + '. Remove the ones it no longer has from ' + m['settings_path'] + ', then run '
                          'enable again. Nothing was changed.')
        if found:
            # Kept, never dropped, like self_addresses: an earlier address of that machine stays refused.
            changes.append('refused_peers ' + name + ' + ' + ', '.join(found)
                           + ' (the kit\'s machine, refused as a client)')
        elif name not in peers:
            changes.append('refused_peers ' + name + ' (not on the tailnet now: nothing to refuse for it yet)')
        peers[name] = recorded + found
    new['refused_peers'] = peers
    return ui_settings.checked(new, instances.current()), changes


def require_proved_settings(m, when):
    if read_settings() != (m['settings'], m['settings_state']):
        raise ValueError('viewer settings changed during ' + when)


def write_settings(doc, *, proved=None) -> None:
    """Written last, after the mapping: a settings path that is no regular file by then (model() already refused
    one that was not) is an error that says the mapping is on, never a refusal that claims nothing changed."""
    path = settings_path()
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(str(path) + ' stopped being a regular file while enabling; the mapping is on, the settings '
                         'were not written. See: omctl host browser viewer status')
    if proved is not None:
        require_proved_settings(proved, 'the mapping change')
    atomic(path, ui_settings.render(doc), 0o644)


# ---------- changing the mapping ----------

def serve_command(port) -> list:
    return [TAILSCALE, 'serve', '--bg', '--https=' + str(port), target()]


def off_command(port) -> list:
    return [TAILSCALE, 'serve', '--https=' + str(port), '--set-path=/', 'off']


def forward_command(port) -> list:
    return [TAILSCALE, 'serve', '--bg', '--tcp=' + str(port), '--proxy-protocol=' + str(PROXY_PROTOCOL), 'tcp://' + forward()]


def forward_off_command(port) -> list:
    return [TAILSCALE, 'serve', '--tcp=' + str(port), 'off']


ADD = {'https': serve_command, 'forward': forward_command}
REMOVE = {'https': off_command, 'forward': forward_off_command}


def run_tailscale(args, *, proved=None) -> None:
    if proved is not None:
        require_proved_settings(proved, 'the mapping readback')
    rc, out = capture(args, timeout=60, stdin=subprocess.DEVNULL)
    if rc != 0:
        raise ValueError(' '.join(args) + ' failed: ' + ((out.splitlines() or ['no message'])[-1][:300]))


def read_serve() -> dict:
    return tailscale_json('serve', 'status', '--json')


def verify(after, before, host, port, form) -> None:
    """Raise unless `after` holds our mapping on the port in `form` and differs from `before` in nothing else."""
    hostport = host + ':' + str(port)
    if not ours(after, host, port, form):
        raise ValueError('tailscale serve did not create the mapping ' + ui_settings.origin_for(host, port) + ' → '
                         + (target() if form == 'https' else 'tcp://' + forward()) + '. See: tailscale serve status')
    if form == 'https' and (after.get('TCP') or {}).get(str(port), {}).get('HTTPS') is not True:
        raise ValueError('port ' + str(port) + ' is not served as HTTPS. See: tailscale serve status')
    if (after.get('AllowFunnel') or {}).get(hostport):
        raise ValueError('Funnel is on for ' + hostport + ': turn it off at once (tailscale funnel --'
                         + ('https' if form == 'https' else 'tcp') + '=' + str(port) + ' off). The viewer must never '
                         'be public.')
    if without_ours(after, host, port) != without_ours(before, host, port):
        raise ValueError('another serve mapping changed while enabling: compare tailscale serve status with what '
                         'you expect.')


def place(m, form) -> tuple:
    """Our mapping in `form` on the settings port: kept, added, or switched from the other form, then read back and
    verified. Tailscale refuses a TCP forwarder on a port that still serves web, and web on one that forwards TCP, so
    a switch removes the earlier form first; when anything fails after that removal, the earlier form is put back
    and verified, and the error says both. Returns (what was done, the serve configuration after)."""
    host, port = m['node']['host'], m['port']
    before = read_serve()
    earlier = form_on(before, host, port)
    proof = {'proved': m} if form == 'forward' else {}
    if earlier != form:
        problems = conflicts(before, host, port)
        if problems:
            raise ValueError('port ' + str(port) + ' stopped being free for the viewer: ' + '; '.join(problems)
                             + '. The mapping was not changed.')
    if earlier is None:
        run_tailscale(ADD[form](port), **proof)
        done = 'added'
    elif earlier == form:
        done = 'kept'
    else:
        try:
            run_tailscale(REMOVE[earlier](port), **proof)
            if ours(read_serve(), host, port, earlier):
                raise ValueError('the ' + describe_form(earlier) + ' mapping on port ' + str(port) + ' is still there')
            run_tailscale(ADD[form](port), **proof)
            after = read_serve()
            verify(after, before, host, port, form)
        except (OSError, ValueError, subprocess.TimeoutExpired) as e:
            raise ValueError('switching port ' + str(port) + ' from ' + describe_form(earlier) + ' to '
                             + describe_form(form) + ' failed: ' + str(e) + '. ' + restore(before, host, port, earlier,
                                                                                          form)) from None
        return 'switched', after
    after = read_serve()
    verify(after, before, host, port, form)
    return done, after


def restore(before, host, port, earlier, form) -> str:
    """Put the earlier form back after a failed switch, verified against the configuration before it."""
    try:
        current = read_serve()
        kept = ours(current, host, port, earlier)
        if ours(current, host, port, form):
            run_tailscale(REMOVE[form](port))
            current = read_serve()
        if not ours(current, host, port, earlier):
            run_tailscale(ADD[earlier](port))
            current = read_serve()
        verify(current, before, host, port, earlier)
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        return ('Putting the earlier mapping back failed too (' + str(e) + '): the viewer may be unreachable. See: '
                'tailscale serve status and omctl host browser viewer status')
    return ('The earlier mapping (' + describe_form(earlier) + ') is '
            + ('still present' if kept else 'back') + ' and verified; nothing else changed.')


# ---------- units ----------

def run_systemctl(*args) -> None:
    rc, out = capture([SYSTEMCTL, *args], timeout=60, stdin=subprocess.DEVNULL)
    if rc:
        raise ValueError('systemctl ' + ' '.join(args) + ' failed: ' + ((out.splitlines() or ['no message'])[-1][:300]))


def start_unit(unit) -> bool:
    """Enable and start a unit unless it is both already; True when something changed."""
    state = unit_state(unit)
    if state['enabled'] and state['active']:
        return False
    run_systemctl('enable', '--now', unit)
    state = unit_state(unit)
    if not (state['enabled'] and state['active']):
        raise ValueError(unit + ' did not start: see systemctl status ' + unit)
    return True


def stop_units(units) -> list:
    """Stop and disable each unit that is on, in order; the ones changed."""
    changed = []
    for unit in units:
        state = unit_state(unit)
        if state['enabled']:
            run_systemctl('disable', '--now', unit)
        elif state['active']:
            run_systemctl('stop', unit)
        else:
            continue
        changed.append(unit)
    return changed


# ---------- certificates ----------

@contextlib.contextmanager
def private_work():
    """A root-only temporary folder, removed afterwards: keys are made and read there, never anywhere else."""
    mask = os.umask(0o077)
    path = None
    try:
        path = pathlib.Path(tempfile.mkdtemp(prefix='ce-viewer-', dir=WORK))
        yield path
    finally:
        os.umask(mask)
        if path is not None:
            shutil.rmtree(path, ignore_errors=True)


def openssl(*args) -> tuple:
    return capture([OPENSSL, *args], timeout=60, stdin=subprocess.DEVNULL)


def check_chain(chain, key, name) -> None:
    """Raise unless the chain's first certificate carries the key's public key, is for `name`, chains to the system's
    trusted CAs and stays valid for at least a day."""
    rc, cert_key = openssl('x509', '-in', str(chain), '-noout', '-pubkey')
    rc2, own_key = openssl('pkey', '-in', str(key), '-pubout')
    if rc or rc2 or cert_key.strip() != own_key.strip():
        raise ValueError('the certificate does not carry this key')
    rc, out = openssl('x509', '-in', str(chain), '-noout', '-checkhost', name)
    if rc or 'does match certificate' not in out:
        raise ValueError('the certificate is not for ' + name)
    rc, out = openssl('x509', '-in', str(chain), '-noout', '-ext', 'subjectAltName')
    if rc or [line.strip() for line in out.splitlines()][1:] != ['DNS:' + name]:
        raise ValueError('the certificate must name exactly ' + name)
    rc, out = openssl('verify', '-CAfile', CA_FILE, '-untrusted', str(chain), str(chain))
    if rc:
        raise ValueError('the chain does not verify against the system CAs (' + safe_message(out, 200)
                         + ')')
    rc, _ = openssl('x509', '-in', str(chain), '-noout', '-checkend', '86400')
    if rc:
        raise ValueError('the certificate expires within a day')


def name_due(name, *, settings_doc=None) -> str | None:
    """Why the private name's certificate must be renewed now (missing, invalid, or a third of its lifetime or less
    left), or None while it is good."""
    cur = current_pair(name, settings_doc)
    if not cur:
        return 'there is none'
    try:
        check_chain(cur['chain'], cur['key'], name)
    except ValueError as e:
        return 'it is invalid: ' + str(e)
    state = certificate_state(cur['chain'], name)
    if state['state'] != 'valid':
        return ('it is due: ' + str(state.get('days_left')) + ' of ' + str(state.get('lifetime_days')) + ' days left'
                if state['state'] == 'due' else 'it is invalid: ' + str(state.get('reason')))
    return None


def pending_dir(name=None) -> pathlib.Path:
    return pathlib.Path(STORE) / PENDING / private_label(name)


def prepare_pending(name=None) -> None:
    """Prove the root-only store can keep a chain before asking ce-edge for an order."""
    for path in (pathlib.Path(STORE), pathlib.Path(STORE) / PENDING, pending_dir(name)):
        if path.is_symlink():
            raise ValueError(str(path) + ' must be a directory, not a link')
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(path, 0o700)
    with tempfile.TemporaryFile(dir=pending_dir(name)) as probe:
        probe.write(b'CE viewer pending store write check\n')
        probe.flush()
        os.fsync(probe.fileno())


def keep_pending(chain, key, name=None) -> None:
    """A chain ce-edge issued, kept with its key before anything else can fail: the next renew installs it instead of
    ordering again (Let's Encrypt allows five duplicate certificates a week)."""
    atomic(pending_dir(name) / certs.KEY, key, 0o600)
    atomic(pending_dir(name) / certs.CHAIN, chain, 0o600)


def drop_pending(name=None) -> None:
    shutil.rmtree(pending_dir(name), ignore_errors=True)
    with contextlib.suppress(OSError):
        pending_dir(name).parent.rmdir()


def take_pending(name=None):
    """(chain, key) of a kept chain, or None."""
    here = pending_dir(name)
    try:
        return (here / certs.CHAIN).read_text(), (here / certs.KEY).read_text()
    except OSError:
        return None


def install_received(name, chain, key, *, settings_doc=None) -> None:
    """Check a chain ce-edge issued against its key, install it, then forget the kept copy. A failure keeps it."""
    with private_work() as work:
        (work / 'chain.pem').write_text(chain)
        (work / 'key.pem').write_text(key)
        try:
            check_chain(work / 'chain.pem', work / 'key.pem', name)
        except ValueError as e:
            raise ValueError('the certificate ce-edge issued for ' + name + ' does not pass the checks here (' + str(e)
                             + '). It is kept in ' + str(pending_dir(name)) + ' and checked again by the next renew, which '
                             'orders nothing new; ' + RENEW + ' --force discards it and orders a new one') from None
    try:
        expected_target = resolved_cert_target(name, settings_doc) if settings_doc is not None else None
        live_doc, live_state = read_settings()
        if settings_doc is not None:
            if live_state != 'valid':
                raise ValueError('viewer settings became unusable during renewal (' + live_state + ')')
            if name not in ui_settings.names(live_doc):
                raise ValueError('viewer private name setting changed during renewal')
            target_dir = resolved_cert_target(name, live_doc)
            if target_dir != expected_target:
                raise ValueError('cert_target changed during renewal')
        else:
            if live_state not in ('valid', 'absent', 'earlier'):
                raise ValueError('viewer settings are not usable (' + live_state + ')')
            target_dir = resolved_cert_target(name, live_doc)
        if target_dir is not None:
            certs.install_pair(target_dir, chain, key)
        else:
            certs.install(private_label(name), chain, key, root=STORE)
    except (OSError, ValueError) as e:
        raise ValueError('installing the certificate ce-edge issued for ' + name + ' failed (' + str(e) + '). It is '
                         'kept, and the next ' + RENEW + ' installs it without a new order') from None
    drop_pending(name)


def request_for(name, work) -> tuple:
    """An EC P-256 key and a request for exactly `name` (empty subject, the name as the only subjectAltName)."""
    if name != VIEWER_NAME:
        raise ValueError('unknown private viewer name')
    private_label(name)  # A closed registry name, before key generation or any other effect.
    key, csr = work / 'key.pem', work / 'request.csr'
    rc, out = openssl('genpkey', '-algorithm', 'EC', '-pkeyopt', 'ec_paramgen_curve:P-256', '-out', str(key))
    if rc:
        raise ValueError('openssl could not make a key: ' + ((out.splitlines() or ['no message'])[-1][:200]))
    rc, out = openssl('req', '-new', '-key', str(key), '-subj', '/', '-addext', 'subjectAltName=DNS:' + name, '-out',
                      str(csr))
    if rc:
        raise ValueError('openssl could not make the request: ' + ((out.splitlines() or ['no message'])[-1][:200]))
    return key, csr


def sign_name(name, *, settings_doc=None) -> None:
    """A new key and request for the private name, signed through ce-edge, kept, checked and installed."""
    try:
        prepare_pending(name)
    except (OSError, ValueError) as e:
        raise ValueError('the pending certificate store cannot keep a chain (' + safe_message(e)
                         + '); no order was made. Repair ' + str(pending_dir(name)) + ' before retrying') from None
    try:
        with private_work() as work:
            key, csr = request_for(name, work)
            chain = edge_sign(csr.read_bytes())
            key_text = key.read_text()
            keep_pending(chain, key_text, name)
    finally:
        # Leave a received chain for diagnosis and retry, but no empty store after a failed edge call.
        for path in (pending_dir(name), pending_dir(name).parent):
            with contextlib.suppress(OSError):
                path.rmdir()
    install_received(name, chain, key_text, settings_doc=settings_doc)


def renew_name(name, force=False, *, settings_doc=None) -> str:
    """Install a chain ce-edge already issued, or renew the private name's certificate when it is due (or forced).
    Returns what happened."""
    if settings_doc is None:
        doc, state = read_settings()
        if state not in ('valid', 'absent', 'earlier'):
            raise ValueError('viewer settings are not usable (' + state + ')')
        settings_doc = doc
    resolved_cert_target(name, settings_doc)
    waiting = take_pending(name)
    if waiting and not force:
        install_received(name, *waiting, settings_doc=settings_doc)
        return 'installed the certificate ce-edge had issued earlier (no new order)'
    if waiting:
        drop_pending(name)
    why = 'forced' if force else name_due(name, settings_doc=settings_doc)
    if why is None:
        state = certificate_state(current_pair(name, settings_doc)['chain'], name)
        return 'kept: ' + str(state['days_left']) + ' of ' + str(state['lifetime_days']) + ' days left'
    sign_name(name, settings_doc=settings_doc)
    return 'renewed through ce-edge (' + why + ')'


def record_certificates(names, *, settings_doc=None, **changes) -> None:
    if settings_doc is None:
        settings_doc = read_settings()[0] or {}
    states = certificate_states(names, settings_doc=settings_doc)
    stamp = now().isoformat(timespec='seconds')
    certificates = {}
    for label, s in states.items():
        if s.get('not_after'):
            entry = {'host': s['host'], 'not_after': s['not_after'],
                     'lifetime_days': s['lifetime_days'], 'at': stamp}
            target_dir = resolved_cert_target(s['host'], settings_doc)
            if target_dir is not None:
                entry['cert_target'] = str(target_dir)
            certificates[label] = entry
    write_record(certificates=certificates, **changes)


# ---------- the signing call to ce-edge ----------

#: Hide user sessions, system bus and host terminals. The protected SSH client configuration
#: pins the caller identity and gateway host key. Only the JSON request goes to stdin.
EDGE_SCRIPT = ('set -e; for d in /run/user /run/dbus; do if [ -d "$d" ]; then '
               '/usr/bin/mount -t tmpfs -o mode=0755,size=64k,nosuid,nodev,noexec ce-hidden "$d" '
               '|| { echo "ce-viewer-cert: cannot hide $d" >&2; exit 70; }; fi; done; '
               '/usr/bin/mount -t devpts -o newinstance,ptmxmode=0666,mode=0600,nosuid,noexec ce-pts /dev/pts '
               '|| { echo "ce-viewer-cert: cannot mount a private devpts" >&2; exit 70; }; '
               'for d in /dev/tty* /dev/console; do if [ -c "$d" ]; then /usr/bin/mount --bind /dev/null "$d" '
               '|| { echo "ce-viewer-cert: cannot mask $d" >&2; exit 70; }; fi; done; '
               'exec /usr/bin/setsid -w "$@"')


def edge_command() -> list:
    """The fixed argv of the signing call: a private mount and PID namespace (EDGE_SCRIPT), then j3w1 with no new
    privileges and no capabilities, a clean environment, and ssh with EDGE_SSH's options. No shell runs as j3w1."""
    owner = ['/usr/bin/setpriv', '--no-new-privs', '--reuid=' + OWNER, '--regid=' + OWNER, '--init-groups',
             '--inh-caps=-all', '--ambient-caps=-all', '--',
             '/usr/bin/env', '-i', 'HOME=' + str(HOME), 'USER=' + OWNER, 'LOGNAME=' + OWNER, 'PATH=/usr/bin',
             *EDGE_SSH]
    return ['/usr/bin/unshare', '--mount', '--pid', '--fork', '--mount-proc', '--kill-child', '--propagation',
            'private', '--', '/usr/bin/bash', '-c', EDGE_SCRIPT, 'ce-viewer-cert', *owner]


def kill(proc) -> None:
    """Stop the call: unshare dies, and --kill-child takes its namespace with it."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(ProcessLookupError):
        proc.kill()
    proc.wait()


def run_bounded(argv, data, timeout, out_max=SIGN_OUT_MAX, err_keep=SIGN_ERR_KEEP) -> tuple:
    """Run argv with `data` as its whole stdin: (exit code, stdout, the last err_keep bytes of stderr). The call is
    stopped, and ValueError raised, when stdout passes out_max bytes or the time runs out."""
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=True)
    out, err = bytearray(), bytearray()
    try:
        with contextlib.suppress(BrokenPipeError):
            proc.stdin.write(data)
        with contextlib.suppress(BrokenPipeError):
            proc.stdin.close()
        deadline = time.monotonic() + timeout
        with selectors.DefaultSelector() as sel:
            sel.register(proc.stdout, selectors.EVENT_READ)
            sel.register(proc.stderr, selectors.EVENT_READ)
            while sel.get_map():
                left = deadline - time.monotonic()
                if left <= 0:
                    kill(proc)
                    raise ValueError('ce-edge did not answer within ' + str(timeout // 60) + ' minutes; the call was '
                                     'stopped')
                for key, _ in sel.select(left):
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        sel.unregister(key.fileobj)
                    elif key.fileobj is proc.stdout:
                        out += chunk
                        if len(out) > out_max:
                            kill(proc)
                            raise ValueError('ce-edge answered with more than ' + str(out_max // 1024) + ' KiB; refused')
                    else:
                        err = (err + chunk)[-err_keep:]
        try:
            proc.wait(timeout=max(1.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            kill(proc)
            raise ValueError('ce-edge did not finish within ' + str(timeout // 60) + ' minutes; the call was stopped')
        return proc.returncode, bytes(out), bytes(err)
    finally:
        if proc.poll() is None:
            kill(proc)
        for stream in (proc.stdout, proc.stderr):
            stream.close()


def edge_failure(rc, err) -> str:
    """Recognize transport failures without echoing remote text."""
    lines = [safe_message(line) for line in err.decode('utf-8', 'replace').splitlines()]
    text = ' '.join(lines)
    key_step = 'Check the dedicated key and host pin in ' + SSH_GUIDE + '.'
    if 'ce-viewer-cert:' in text:
        return 'The signing process reported a confinement failure. Check the local namespace setup.'
    if rc == 255:
        if 'Host key verification failed.' in text or 'REMOTE HOST IDENTIFICATION HAS CHANGED' in text:
            return 'Gateway SSH host-key verification failed. ' + key_step
        if re.search(r'Connection (?:refused|timed out)|(?:server .* )?not responding|No route to host', text, re.I):
            return 'The gateway is unreachable over SSH (connection refused, timed out, or server not responding).'
        if any(re.search(r'(?:^|: )Permission denied(?: \([a-z0-9, -]+\))?\.?$', line, re.I) for line in lines):
            return 'dev could not log in to the gateway with its dedicated key (permission denied). ' + key_step
        return 'Gateway SSH connection failed. ' + key_step
    return 'Gateway signing failed (exit ' + str(rc) + ').'


def edge_sign(csr, *, name=VIEWER_NAME) -> str:
    """Request one certificate for the registered viewer. Keep its private key local."""
    if name != VIEWER_NAME:
        raise ValueError('unknown private viewer name')
    private_label(name)
    if (not isinstance(csr, bytes) or len(csr) > 8192 or not re.fullmatch(
            rb'-----BEGIN CERTIFICATE REQUEST-----\r?\n[A-Za-z0-9+/=\r\n]+-----END CERTIFICATE REQUEST-----[\r\n]*', csr)):
        raise ValueError('invalid viewer certificate request')
    request = edge_request('cert.sign', {'hostname': name, 'csr': csr.decode('ascii')})
    unknown = 'Signing outcome unknown. The daily renewal tries again. Check the gateway before using --force.'
    try:
        rc, out, err = run_bounded(edge_command(), request, SIGN_TIMEOUT)
    except (OSError, ValueError):
        raise ValueError(unknown) from None
    if rc:
        raise ValueError(edge_failure(rc, err) + ' ' + unknown)
    try:
        result = edge_reply(out)
    except ValueError:
        raise ValueError(unknown) from None
    chain = result.get('chain')
    if result.get('hostname') != name or not isinstance(chain, str) or not chain.isascii() or not re.fullmatch(
            r'(?:-----BEGIN CERTIFICATE-----\r?\n[A-Za-z0-9+/=\r\n]+-----END CERTIFICATE-----[\r\n]*)+', chain):
        raise ValueError('Invalid gateway certificate response. ' + unknown)
    return chain


# ---------- proving the terminator ----------

PROXY_SIGNATURE = b'\r\n\r\n\x00\r\nQUIT\n'


def proxy_header(source, destination) -> bytes:
    """A PROXY v2 header for a TCP over IPv4 connection, as tailscaled sends one."""
    return (PROXY_SIGNATURE + bytes([0x21, 0x11]) + struct.pack('!H', 12) + socket.inet_aton(source[0])
            + socket.inet_aton(destination[0]) + struct.pack('!HH', source[1], destination[1]))


def first_certificate(chain) -> bytes:
    match = re.search(r'-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----', chain, re.S)
    if not match:
        raise ValueError('no certificate in the installed chain')
    return ssl.PEM_cert_to_DER_cert(match.group(0))


def probe(server_name, host_header, expected, source, address=None, timeout=10, *, target=None) -> str:
    """Connect to the terminator as tailscaled does for a connection from this machine to its own tailnet address
    (root's connection, a PROXY v2 header naming `source`, this machine's tailnet IPv4: the terminator refuses any
    source outside Tailscale's ranges), complete a TLS handshake for server_name, and ask for /browser. Raise unless the
    certificate is `expected` (DER) and the intended controller's 403 answers the fresh challenge for this origin.
    Returns the status line."""
    address = address or VIEWER_TLS_ADDRESS
    if target is None:
        target = '/browser'
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE       # the certificate is compared with the installed one instead
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.set_alpn_protocols(['http/1.1'])
    nonce = secrets.token_hex(16)
    with socket.create_connection(address, timeout=timeout) as raw:
        raw.sendall(proxy_header((source, raw.getsockname()[1]), (source, address[1])))
        with context.wrap_socket(raw, server_hostname=server_name) as tls:
            if tls.getpeercert(binary_form=True) != expected:
                raise ValueError(server_name + ': the terminator presents another certificate than the installed one')
            request = ('GET ' + target + ' HTTP/1.1\r\nHost: ' + host_header + '\r\n'
                       + ui_web.VIEWER_PROBE_HEADER + ': ' + nonce + '\r\nConnection: close\r\n\r\n')
            tls.sendall(request.encode('ascii'))
            head = b''
            while b'\r\n\r\n' not in head and len(head) < ui_web.MAX_HEAD:
                chunk = tls.recv(ui_web.MAX_HEAD - len(head))
                if not chunk:
                    break
                head += chunk
    block, end, _ = head.partition(b'\r\n\r\n')
    status, *lines = block.decode('latin-1').split('\r\n')
    if not re.match(r'HTTP/1\.[01] 403\b', status):
        raise ValueError(server_name + ': the UI did not answer behind the terminator (got '
                         + (repr(status[:80]) if status else 'nothing') + ', expected 403 for this machine)')
    headers = [line.partition(':') for line in lines]
    proofs = [value.strip() for key, _, value in headers if key.lower() == ui_web.VIEWER_PROBE_HEADER]
    if not end or proofs != [nonce + ':' + instances.current().name]:
        raise ValueError(server_name + ': no fresh proof from the expected controller at ' + host_header)
    return status


def prove_terminator(m) -> list:
    """Each origin through the terminator, a few tries while its service starts: the lines proved."""
    source = next((a for a in m['node']['addresses'] if '.' in a), None)
    if source is None:
        raise ValueError('tailscale status --json names no tailnet IPv4 of this machine to prove the terminator from')
    out = []
    for origin in m['origins']:
        host = ui_settings.origin_host(origin)
        name = host.rsplit(':', 1)[0] if ':' in host else host
        cur = current_pair(name)
        if not cur:
            raise ValueError('no installed certificate for ' + name)
        expected = first_certificate(cur['chain'].read_text())
        for attempt in range(3):
            try:
                out.append(name + ': ' + probe(name, host, expected, source))
                break
            except (OSError, ssl.SSLError) as e:
                if attempt == 2:
                    raise ValueError(name + ': the terminator does not serve (' + type(e).__name__ + ': ' + str(e)[:200]
                                     + ')') from None
                time.sleep(1)
    return out


# ---------- enable ----------

def prepare_enable(m):
    if m.get('door'):
        raise Refused('This page is served by gateway-door.socket (cert_target is set); do not run viewer enable.')
    if not m['node']['host']:
        raise Refused('This machine has no tailnet DNS name (is Tailscale up, with MagicDNS?). Nothing was changed.')
    if not m['node']['https'] and not m['names']:
        raise Refused(CERTS_GUIDANCE)
    if m['names'] and (m['settings'] or {}).get('origin') != m['origin']:
        raise Refused('The name-mode settings\' origin is not this machine\'s current origin (' + m['origin'] + '). '
                      'Before enabling the private name, remove names from ' + m['settings_path'] + ', run ' + ENABLE
                      + ' (Serve mode moves the origin), then add names and run ' + ENABLE + ' again. Nothing was '
                      'changed.')
    problems = m['conflicts']
    if problems:
        raise Refused('Port ' + str(m['port']) + ' is not free for the viewer: ' + '; '.join(problems) + '. This command '
                      'never changes another mapping. Free the port, or set another "port" in ' + m['settings_path']
                      + ', then run enable again. Nothing was changed.')
    doc, changes = settings_for(m)
    form = 'forward' if needs_forward(m) else 'https'
    return doc, changes, form


def enable(do_apply) -> int:
    m = model(dns=True)
    doc, changes, form = prepare_enable(m)
    if not do_apply:
        echo(render(m) + '\n\nWould:\n' + '\n'.join('  - ' + step for step in plan(m, form, changes))
             + '\n\nNo changes made. Add apply to enable it.')
        return 0
    require_host(DEV_HOST, root=True)
    if needs_dns(m):
        refusal = dns_refusal(m)
        if refusal:
            raise Refused(refusal)
    with lock(LOCK, timeout=0):
        return (enable_names if form == 'forward' else enable_serve)(m, doc, changes)


def plan(m, form, changes) -> list:
    host, port, current = m['node']['host'], m['port'], m['mapping']['form']
    steps = []
    if form == 'forward':
        steps.append('check public DNS: ' + '; '.join(server + ' ' + row['state'] + ' ('
                     + (', '.join(row['answers']) or row['status']) + ')' for rows in (m['dns'] or {}).values()
                     for server, row in rows.items()))
        refusal = dns_refusal(m)
        if refusal and needs_dns(m):
            return steps + ['refuse before any change: ' + refusal]
        if refusal:
            steps.append('warn about public DNS; repair the name mode already on without switching the mapping')
        unknown = [server for rows in (m['dns'] or {}).values() for server, row in rows.items()
                   if row['state'] == 'unknown']
        if unknown and not refusal:
            steps.append('try public DNS again through ' + ', '.join(unknown) + ' when those resolvers can answer; '
                         "every resolver that answered gave only this machine's tailnet addresses")
        name = m['names'][0]
        cert = m['certificates'].get(private_label(name)) or {}
        sign = ('make an EC P-256 key and a request for ' + name + ' here, request cert.sign from the gateway, '
                + 'check the chain against the key, and install it in '
                + str(certs.label_dir(private_label(name), STORE)))
        if cert.get('pending'):
            steps.append('check and install the certificate ce-edge already issued for ' + name + ' (no new order)')
        elif cert.get('state') == 'valid':
            steps.append('keep the certificate of ' + name + ' (' + str(cert['days_left']) + ' days left)')
        elif cert.get('state') == 'unknown':
            steps.append('check the certificate of ' + name + ' (readable only with sudo); when it is missing, invalid '
                         'or due: ' + sign)
        else:
            steps.append(sign + ' (now: ' + str(cert.get('state', 'missing')) + ')')
        socket_step = ('keep the terminator running' if unit_on(m['units'][terminator()[0]]) else
                       'systemctl enable --now ' + terminator()[0])
        steps.append(socket_step
                     + ', then prove it serves ' + ', '.join(m['origins']) + ' (on ' + forward() + ': a PROXY v2 header, '
                     'the installed TLS certificate, and a fresh 403 proof from the expected controller)')
    if current == form:
        steps.append('keep the mapping')
    elif current is None:
        steps.append(' '.join(ADD[form](port)))
    else:
        steps.append('switch port ' + str(port) + ': ' + ' '.join(REMOVE[current](port)) + ', then '
                     + ' '.join(ADD[form](port)) + ' (on failure, put the ' + describe_form(current)
                     + ' mapping back)')
    steps.append('read the serve configuration back and verify ' + ', '.join(m['origins']) + ' → '
                 + (target() if form == 'https' else 'tcp://' + forward() + ' (PROXY v2)') + ', and that nothing else '
                 'changed')
    steps.append('then ' + ('write ' + m['settings_path'] + ': ' + ', '.join(changes) if changes else
                            'keep ' + m['settings_path']))
    if form == 'forward':
        steps.append('keep the renewal scheduled' if unit_on(m['units'][RENEWAL[0]]) else
                     'systemctl enable --now ' + RENEWAL[0] + ' (daily: ' + RENEW + ')')
    else:
        on = [u for u in stoppable_units() if u in m['units'] and unit_on(m['units'][u])]
        if on:
            steps.append('then stop and disable ' + ', '.join(on) + ' (name mode\'s terminator and renewal)')
    return steps


def finish_settings(m, doc, changes) -> None:
    # Only now, with the new mapping verified: written first, a failed serve on a new port would leave the UI
    # answering only at an origin nothing maps, while the earlier mapping still leads to it (DELTAB-6).
    if changes or m['settings_state'] == 'absent':
        proof = {'proved': m} if m['names'] else {}
        write_settings(doc, **proof)
    elif m['names']:
        require_proved_settings(m, 'the mapping readback')


def finish_enable(m, doc, changes, form, placed) -> list:
    """Finish settings and units independently. A record retry records the actual enable result.

    A failure here must describe the live mapping, settings and units; it cannot pretend the switch was rolled back.
    """
    problems, units_changed = [], []
    settings_ok = False
    try:
        finish_settings(m, doc, changes)
        settings_ok = True
    except (OSError, ValueError) as e:
        problems.append('writing settings failed (' + safe_message(e, 250) + ')')
    try:
        if form == 'https':
            units_changed = stop_viewer_units()
        elif settings_ok and start_unit(RENEWAL[0]):
            units_changed = [RENEWAL[0]]
    except (OSError, ValueError) as e:
        problems.append('finishing units failed (' + safe_message(e, 250) + ')')

    def failure():
        current, state = read_settings()
        settings = ('settings match the requested configuration' if current == doc else
                    'settings do not match the requested configuration (' + safe_message(state, 100) + ')')
        units = '; '.join(render_unit(u, unit_state(u)) for u in terminator() + RENEWAL[:1])
        return (('The mapping already changed to ' if placed != 'kept' else 'The mapping is already on in ')
                + describe_form(form) + ' on port ' + str(m['port']) + ' and was verified. ' + settings + '. '
                + units + '. Certificates are kept in ' + str(STORE) + '.'
                + (' ' + '; '.join(problems) + '.' if problems else '')
                + ' Next: ' + ENABLE + ', then omctl host browser viewer status.')

    stamp = now().isoformat(timespec='seconds')
    record_error = None
    for attempt in range(2):
        message = failure() if problems else 'enabled in ' + ('Serve' if form == 'https' else 'name') + ' mode'
        try:
            record_certificates(m['names'], settings_doc=doc, enable={
                'at': stamp, 'ok': not problems, 'message': message, 'mode': m['mode']})
            break
        except (OSError, ValueError) as e:
            record_error = safe_message(e, 250)
            if attempt == 1:
                warning = ('The diagnostic record ' + str(record_path()) + ' could not be written (' + record_error
                           + '); status has no fresh record. Repair ' + str(record_path()) + ' before retrying.')
                if problems or form == 'forward':
                    raise ValueError(failure() + ' ' + warning) from None
                echo('  ! Serve-mode enable completed. ' + warning)
    else:
        return units_changed  # Serve mode works independently of name mode's diagnostic record.
    if record_error:
        echo('  ! The diagnostic record write failed (' + record_error + '); the retry recorded the enable outcome.')
    if problems:
        raise ValueError(failure() + ' The failure was recorded in ' + str(record_path()) + '.')
    return units_changed


def report_left(after, m) -> None:
    host, port = m['node']['host'], m['port']
    left = [p for p in our_ports(after, host) if p != port]
    if left:
        echo('  The earlier mapping on port ' + ', '.join(map(str, left)) + ' still leads to the viewer, which now '
             'answers only at ' + m['origin'] + '. To keep one mapping: ' + DISABLE + ' (it removes every mapping of '
             'the viewer), then ' + ENABLE + '.')


def viewer_url(origin: str) -> str:
    return origin + '/browser'


def enable_serve(m, doc, changes) -> int:
    done, after = place(m, 'https')
    stopped = finish_enable(m, doc, changes, 'https', done)
    echo('✓ The private viewer is on: ' + viewer_url(m['origin']) + ' (only ' + doc['owner_login'] + ', on the tailnet).')
    if done == 'switched':
        echo('  Switched from name mode back to Serve mode: Tailscale Serve terminates HTTPS again.')
    if stopped:
        echo('  Stopped and disabled: ' + ', '.join(stopped) + '. The certificates stay in ' + str(STORE) + '.')
    if changes:
        echo('  Settings written: ' + ', '.join(changes) + '.')
    if done == 'kept' and not stopped and not changes:
        echo('  Nothing changed.')
    report_left(after, m)
    return 0


def enable_names(m, doc, changes) -> int:
    name = m['names'][0]
    done = []
    try:
        why = name_due(name, settings_doc=m['settings'])
        waiting = take_pending(name)
        if waiting:
            install_received(name, *waiting, settings_doc=m['settings'])
            done.append('installed the certificate ce-edge had issued earlier for ' + name)
        elif why:
            sign_name(name, settings_doc=m['settings'])
            done.append('installed a certificate for ' + name + ' signed through ce-edge (' + why + ')')
    except (OSError, ValueError) as e:
        raise ValueError(certificate_failure('the certificate of ' + name, e, m, 'fix what it says, then run '
                                             + ENABLE)) from None
    # 3: the terminator, proved before Tailscale Serve is pointed at it.
    socket_before, started = unit_state(terminator()[0]), False
    socket_was_on = unit_on(socket_before)
    try:
        started = start_unit(terminator()[0])
        proved = prove_terminator(m)
        require_proved_settings(m, 'the TLS proof')
    except (OSError, ValueError) as e:
        stopped = [] if socket_was_on else stop_units(TERMINATOR)
        raise ValueError('the terminator could not be started and proved: ' + str(e) + '. ' + ('It was stopped again; '
                         if stopped else '') + 'the mapping was not changed: the viewer keeps its current mode. See: '
                         'systemctl status ' + terminator()[1] + ', then run ' + ENABLE) from None
    if started:
        done.append('started ' + terminator()[0])
    # 4 and 5: the mapping, then the settings.
    try:
        placed, after = place(m, 'forward')
    except ValueError as e:
        if started and not socket_was_on:
            stop_units(TERMINATOR)
            raise ValueError(str(e) + ' The terminator this enable started is stopped again.') from None
        raise
    if placed != 'kept':
        done.append({'added': 'mapped', 'switched': 'switched from Serve mode to'}[placed] + ' port ' + str(m['port'])
                    + ' → tcp://' + forward() + ' (PROXY v2)')
    # 5 and 6: settings, then renewal; every post-switch failure still records the resulting state.
    if finish_enable(m, doc, changes, 'forward', placed):
        done.append('scheduled the renewal (' + RENEWAL[0] + ')')
    echo('✓ The private viewer is on: ' + ', '.join(viewer_url(origin) for origin in m['origins'])
         + ' (only ' + doc['owner_login'] + ', on the tailnet), through the TLS terminator.')
    for line in proved:
        echo('  Proved: ' + line)
    for line in done:
        echo('  ' + line[0].upper() + line[1:] + '.')
    if changes:
        echo('  Settings written: ' + ', '.join(changes) + '.')
    if not done and not changes:
        echo('  Nothing changed.')
    for item in name_attention(dict(m, mapping=dict(m['mapping'], form='forward'), units={
            unit: unit_state(unit) for unit in terminator() + RENEWAL},
            certificates=certificate_states(m['names'], settings_doc=doc),
            renewal=shared_renewal())):
        echo('  ! ' + item)
    report_left(after, m)
    return 0


def certificate_failure(what, error, m, step) -> str:
    return (what + ' could not be ensured: ' + safe_message(error) + '. Nothing else was changed: the viewer keeps its current '
            'mode' + (' (' + describe_form(m['mapping']['form']) + ', at ' + m['origin'] + ')' if m['mapping']['form']
                      else ' (off)') + '. Next: ' + step)


# ---------- disable ----------

def disable(do_apply) -> int:
    m = model()
    if m.get('door'):
        raise Refused('This page is served by gateway-door.socket (cert_target is set); do not run viewer disable.')
    host = m['node']['host'] or ''
    ports = m['mapping']['ports']
    units = [u for u in stoppable_units() if u in m['units'] and unit_on(m['units'][u])]
    if not ports and not units:
        echo('The private viewer is not mapped; nothing to do.' + ('' if do_apply else ' No changes made.'))
        return 0
    if not do_apply:
        echo(render(m) + '\n\nWould:\n' + '\n'.join('  - ' + ' '.join(REMOVE[m['mapping']['forms'][str(p)]](p))
                                                   for p in ports)
             + ('\n  - verify that only this mapping went away' if ports else '')
             + ''.join('\n  - systemctl ' + ('disable --now ' if m['units'][u]['enabled'] else 'stop ') + u
                       for u in units)
             + '\n  - keep ' + m['settings_path'] + ' and the certificates in ' + str(STORE)
             + '\n\nNo changes made. Add apply to disable it.')
        return 0
    require_host(DEV_HOST, root=True)
    with lock(LOCK, timeout=0):
        for port in ports:
            before = read_serve()
            form = form_on(before, host, port)
            if form is None:
                continue
            run_tailscale(REMOVE[form](port))
            after = read_serve()
            if ours(after, host, port):
                raise ValueError('the mapping on port ' + str(port) + ' is still there. See: tailscale serve status')
            if without_ours(after, host, port) != without_ours(before, host, port):
                raise ValueError('another serve mapping changed while disabling: compare tailscale serve status with '
                                 'what you expect.')
        stopped = stop_viewer_units()
    echo('✓ The private viewer is off. ' + m['settings_path'] + ' is kept for the next enable.')
    if stopped:
        echo('  Stopped and disabled: ' + ', '.join(stopped) + '. The certificates stay in ' + str(STORE) + '.')
    return 0


# ---------- renew ----------

def renew(do_apply, force=False) -> int:
    m = model()
    if m['settings_state'] not in ('valid', 'absent', 'earlier'):
        raise Refused('The settings file is not usable (' + m['settings_state'] + '). Fix or remove '
                      + m['settings_path'] + ', then run renew again. Nothing was changed.')
    host = m['node']['host']
    if not host:
        echo('This machine has no tailnet DNS name (is Tailscale up, with MagicDNS?). Nothing to renew.')
        return 0
    if not m['names']:
        echo('Serve mode: the settings name no private name, and Tailscale renews the certificate it serves itself. '
             'Nothing to renew.')
        return 0
    door = bool(m.get('door'))
    mapped = m['mapping']['form'] == 'forward'
    if not mapped and not door:
        echo('The private name is not mapped yet. Renewal installs certificates in ' + str(STORE)
             + ' and keeps the mapping as it is; to enable the name: ' + ENABLE)
    name = m['names'][0]
    if not do_apply:
        cert = m['certificates'].get(private_label(name)) or {}
        echo(render(m) + '\n\nWould:'
             + '\n  - ' + ('discard the kept certificate and renew the certificate of ' + name
                           + ' through the gateway: forced (one new order)' if force and cert.get('pending') else
                           'renew the certificate of ' + name + ' through the gateway: forced (one new order)' if force else
                           'install the certificate the gateway already issued (no new order)' if cert.get('pending') else
                           'keep the certificate of ' + name + ' (' + str(cert.get('days_left')) + ' days left)'
                           if cert.get('state') == 'valid' else
                           'renew the certificate of ' + name + ' through the gateway when it is missing, invalid or due '
                           '(now: ' + str(cert.get('state')) + ')')
             + '\n\nNo changes made. Add apply to renew.')
        return 0
    require_host(DEV_HOST, root=True)
    results, problems = [], []
    record_error = None
    with lock(LOCK, timeout=0):
        try:
            results.append(name + ': ' + renew_name(name, force, settings_doc=m['settings']))
        except (OSError, ValueError) as e:
            problems.append('the certificate of ' + name + ': ' + safe_message(e))
        stamp = now().isoformat(timespec='seconds')
        try:
            record_certificates(m['names'], settings_doc=m['settings'],
                                renewal={'at': stamp, 'ok': not problems,
                                         'message': safe_message('; '.join(problems) or '; '.join(results))})
        except (OSError, ValueError) as e:
            record_error = ('The diagnostic record ' + str(record_path()) + ' could not be written (' + safe_message(e, 250)
                            + '); status has no fresh record. Repair the record before retrying.')
    for line in results:
        echo('✓ ' + line)
    if problems or record_error:
        raise ValueError(('renewal failed: ' + safe_message('; '.join(problems)) if problems else
                          'Renewal completed: ' + safe_message('; '.join(results)))
                         + ('. ' + record_error if record_error else '')
                         + ('. The door keeps serving the installed certificates.' if door else
                            '. The terminator keeps serving the installed certificates.' if mapped else
                            '. The mapping was not changed; to enable the name: ' + ENABLE))
    return 0


# ---------- entry ----------

def parser():
    ap = argparse.ArgumentParser(prog='omctl host browser viewer', description=__doc__.splitlines()[0])
    ap.add_argument('action', choices=ACTIONS)
    ap.add_argument('--json', action='store_true')
    ap.add_argument('--force', action='store_true', help='With renew: renew the private name\'s certificate now.')
    return ap


def main(argv=None) -> int:
    from ce_core import take_apply
    argv, do_apply = take_apply(list(sys.argv[1:] if argv is None else argv))
    a = parser().parse_args(argv)
    if a.json and a.action != 'status':
        raise ValueError('--json is for status.')
    if a.force and a.action != 'renew':
        raise ValueError('--force is for renew.')
    if do_apply and a.action not in MUTATING:
        raise ValueError(a.action + ' changes nothing; it takes no apply.')
    if a.action == 'status':
        m = model(dns=True)
        print(json.dumps(m, indent=2, sort_keys=True) if a.json else render(m))
        return 1 if m['attention'] else 0
    if a.action == 'renew':
        return renew(do_apply, a.force)
    return {'enable': enable, 'disable': disable}[a.action](do_apply)


if __name__ == '__main__':
    sys.exit(main())
