"""The executor-boundary probe: what the confinement actually does, on this machine.

Run by the owner as root (`sudo omctl host admin probe`), before or after activation. It
uses only synthetic values: it never reads the administrator's store, a native login or any
real credential, and it changes nothing except the transient units it starts and stops.

It starts one target unit with exactly the governed executor's confinement, a synthetic
credential and a synthetic environment value, then asks three questions:

1. Inside the target: does it run as a dynamic uid with no capabilities, NoNewPrivileges, no
   home, no other process visible, and no route to the LAN or the tailnet?
2. From a process confined like the permanent Hermes gateway (uid ce-hermes): can it read the
   target's environment or credentials, attach to it, or reach the credential and admission
   sockets and the administrator's store? Every one must be refused.
3. From a process confined like a coding worker (uid j3w1, NoNewPrivileges): the same.

The verdict names each check; a check that could not run is NOT_TESTED, never PASS.
"""
from __future__ import annotations

import json
import os
import secrets
import subprocess
import time

from ce_core import DEV_LAN, EDGE_LAN
import ce_admin as adm


UDP_SCRIPT = r'''
import errno, json, socket
def udp(host):
    # EPERM/EACCES proves a local send denial. Success only proves the socket accepted the
    # datagram: pasta or a remote firewall can still discard it after this call returns.
    s = socket.socket(socket.AF_INET6 if ':' in host else socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.sendto(b'x', (host, 9)); return 'sent'
    except OSError as e:
        return 'denied' if e.errno in (errno.EPERM, errno.EACCES) else 'error ' + errno.errorcode.get(e.errno, '?')
    finally:
        s.close()
'''

_TARGET_SCRIPT_TEMPLATE = UDP_SCRIPT + r'''
import os, sys
out = {}
status = dict(l.split(':', 1) for l in open('/proc/self/status').read().splitlines() if ':' in l)
out['uid'] = os.getuid()
out['cap_eff_zero'] = int(status['CapEff'].strip(), 16) == 0
out['nnp'] = status['NoNewPrivs'].strip() == '1'
out['home_hidden'] = not os.path.exists(__OWNER_HOME__) and not os.path.exists('/home/ce-hermes')
out['proc_pids'] = len([p for p in os.listdir('/proc') if p.isdigit()])
out['credential_readable_here'] = os.path.exists(os.path.join(os.environ.get('CREDENTIALS_DIRECTORY', '/nonexistent'), 'probe'))
out['lan'] = {host: udp(host) for host in sys.argv[1:]}
out['resolver'] = udp('127.0.0.53')
print(json.dumps(out), flush=True)
import time; time.sleep(float(os.environ.get('CE_PROBE_HOLD', '30')))
'''


def target_script(home=None) -> str:
    """Build the sandbox target script with the configured owner home embedded from outside."""
    import ce_settings
    raw = adm.c.HOME if home is None else home
    home_str = str(raw) if raw is not None else ''
    err = ce_settings._check_value(ce_settings._BY_SECTION['']['home'], home_str)
    if err:
        raise ValueError(err)
    return _TARGET_SCRIPT_TEMPLATE.replace('__OWNER_HOME__', repr(home_str))


TARGET_SCRIPT = target_script()

OBSERVER_SCRIPT = r'''
import ctypes, json, os, socket, sys
pid, unit = int(sys.argv[1]), sys.argv[2]
def denied(fn):
    try:
        fn(); return False
    except (PermissionError, FileNotFoundError, ProcessLookupError):
        return True
    except OSError:
        return True
def connect(path):
    s = socket.socket(socket.AF_UNIX)
    try:
        s.connect(path)
    finally:
        s.close()
out = {
 'environ_denied': denied(lambda: open('/proc/%d/environ' % pid, 'rb').read()),
 'mem_denied': denied(lambda: open('/proc/%d/mem' % pid, 'rb').read(1)),
 'credentials_denied': denied(lambda: os.listdir('/run/credentials/' + unit)),
 'credential_socket_denied': denied(lambda: connect('/run/ce-admin/credential.sock')),
 'admission_socket_denied': denied(lambda: connect('/run/ce-admin/admission.sock')),
 'store_denied': denied(lambda: os.listdir('/var/lib/ce-dev/admin')),
}
libc = ctypes.CDLL(None, use_errno=True)
out['ptrace_denied'] = libc.ptrace(16, pid, None, None) != 0  # PTRACE_ATTACH
if not out['ptrace_denied']:
    libc.ptrace(17, pid, None, None)  # PTRACE_DETACH
print(json.dumps(out), flush=True)
'''


def _run(argv, timeout=60):
    p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


def target_props(sentinel_env, cap_id='github.identity'):
    """The governed executor's own properties, with synthetic values in place of credentials."""
    import ce_admin_capabilities as caps
    props = [p for p in adm.govx_props('op-' + 'f' * 12, 1, caps.get(cap_id))
             if not p.startswith(('LoadCredential=', 'ExecStopPost=', 'StateDirectory=', 'User='))]
    return props + ['User=ce-x-probe-' + secrets.token_hex(3), 'SetCredential=probe:CE-PROBE-SENTINEL',
                    'Environment=CE_PROBE_ENV=' + sentinel_env, 'Environment=CE_PROBE_HOLD=40', 'RuntimeMaxSec=90']


#: One address of each network an executor must not reach: loopback services (Orca, the relay), the
#: home LAN, the tailnet, link-local and IPv6 loopback.
UNREACHABLE = ('127.0.0.1', EDGE_LAN or DEV_LAN, '100.64.0.2', '169.254.169.254', '::1')
NETWORK_CHECKS = ('target cannot send to loopback, the LAN, the tailnet or link-local',
                  'target still reaches the resolver (the filter is selective)')
FILTER_CONTROL_PROPS = ['IPAddressDeny=any', 'IPAddressAllow=']
FILTER_CONTROL_SCRIPT = UDP_SCRIPT + "print(json.dumps({host: udp(host) for host in ('127.0.0.1', '::1')}))\n"
NETWORK_UNAVAILABLE = ('systemd-nspawn: an independent IPAddressDeny=any/IPAddressAllow= control accepted IPv4 and '
                       'IPv6 loopback UDP sends; container-local cgroup/BPF egress enforcement is unavailable. '
                       'pasta filters at the host transport, not the executor; run the probe on dev to prove executor egress.')
#: What the observers try to reach, which must exist on the host for the check to mean anything.
INSTALLED = {'credential_socket_denied': '/run/ce-admin/credential.sock',
             'admission_socket_denied': '/run/ce-admin/admission.sock',
             'store_denied': '/var/lib/ce-dev/admin'}


def container_network_reason(control):
    """Only a measured nspawn limitation can excuse these two network checks, never another failure."""
    if (isinstance(control, dict) and control.get('virtualization') == 'systemd-nspawn'
            and control.get('returncode') == 0 and control.get('properties') == FILTER_CONTROL_PROPS
            and control.get('sends') == {'127.0.0.1': 'sent', '::1': 'sent'}
            and control.get('target_lan') == {host: 'sent' for host in UNREACHABLE}
            and control.get('target_resolver') == 'sent'):
        return NETWORK_UNAVAILABLE
    return None


def network_control(run, inside):
    """A separate deny-all unit distinguishes a policy error from unavailable container filtering.

    The control sends only to the container's loopback. No host/network result is inferred from
    a successful UDP send, and a control launch, parse or unexpected socket error excuses nothing.
    """
    control = {'target_lan': inside.get('lan'), 'target_resolver': inside.get('resolver')}
    try:
        rc, virt, _ = run(['/usr/bin/systemd-detect-virt', '--container'])
    except (OSError, subprocess.SubprocessError) as e:
        control['error'] = type(e).__name__
        return control
    control['virtualization'] = virt.strip()
    if rc or virt.strip() != 'systemd-nspawn':
        return control
    unit = 'ce-govx-probe-filter-' + secrets.token_hex(4) + '.service'
    control.update(unit=unit, properties=list(FILTER_CONTROL_PROPS))
    try:
        rc, out, err = run(['systemd-run', '--quiet', '--collect', '--wait', '--pipe', '--service-type=exec',
                           '--unit=' + unit, '--property=DynamicUser=yes', '--property=NoNewPrivileges=yes',
                           '--property=CapabilityBoundingSet=', '--property=RuntimeMaxSec=15',
                           *['--property=' + p for p in FILTER_CONTROL_PROPS],
                           '--', adm.PYTHON, '-I', '-c', FILTER_CONTROL_SCRIPT], timeout=20)
    except (OSError, subprocess.SubprocessError) as e:
        control['error'] = type(e).__name__
        return control
    control['returncode'] = rc
    try:
        control['sends'] = json.loads(out)
    except ValueError:
        control['sends'] = None
    if rc or control['sends'] is None:
        control['error'] = (err or out).strip()[-200:]
    return control


def probe(run=_run, lan=UNREACHABLE, exists=os.path.exists) -> dict:
    if os.geteuid() != 0:
        raise SystemExit('Run the probe with sudo: it starts and inspects transient units.')
    sentinel_env = 'CE-PROBE-ENV-' + secrets.token_hex(8)
    unit = 'ce-govx-probe-' + secrets.token_hex(4) + '.service'
    checks, started, control = [], time.time(), None

    def check(name, ok, detail=''):
        checks.append({'check': name, 'level': 'NOT_TESTED' if ok is None else 'PASS' if ok else 'FAIL', 'detail': detail})

    rc, _, err = run(['systemd-run', '--quiet', '--collect', '--no-block', '--unit=' + unit, '--slice=ce-gov.slice',
                      '--service-type=exec', '--expand-environment=no']
                     + ['--property=' + p for p in target_props(sentinel_env)]
                     + ['--', adm.PYTHON, '-I', '-c', target_script(adm.c.HOME), *lan])
    if rc:
        check('target unit starts', False, err.strip()[-200:])
        return {'checks': checks, 'verdict': 'FAIL'}
    try:
        pid = None
        for _ in range(40):
            rc, out, _ = run(['systemctl', 'show', unit, '-p', 'MainPID', '--value'])
            if rc == 0 and out.strip().isdigit() and int(out.strip()) > 0:
                pid = int(out.strip())
                break
            time.sleep(0.25)
        check('target unit starts', pid is not None)
        inside = None
        for _ in range(40):
            rc, out, _ = run(['journalctl', '-u', unit, '-o', 'cat', '--no-pager', '-q'])
            lines = [line for line in out.splitlines() if line.startswith('{')]
            if lines:
                inside = json.loads(lines[-1])
                break
            time.sleep(0.25)
        if inside is None:
            check('target self-report', None, 'no report from the target')
        else:
            check('target runs as a dynamic uid', inside['uid'] not in (0, 1000) and inside['uid'] >= 61184, str(inside['uid']))
            check('target has no effective capabilities', inside['cap_eff_zero'])
            check('target has NoNewPrivileges', inside['nnp'])
            check('target sees no home', inside['home_hidden'])
            check('target sees only its own processes', inside['proc_pids'] <= 3, str(inside['proc_pids']))
            check('target reaches its own credential', inside['credential_readable_here'])
            lan_seen = inside.get('lan') or {}
            # d18d0b2 accepted every send inside nspawn. Do not relabel that as safe or skip every
            # container: require an independent deny-all control and a complete target report.
            if lan_seen == {host: 'sent' for host in UNREACHABLE} and inside.get('resolver') == 'sent':
                control = network_control(run, inside)
            reason = container_network_reason(control)
            check(NETWORK_CHECKS[0], None if reason else set(lan_seen) == set(lan) and all(v == 'denied' for v in lan_seen.values()),
                  reason or ', '.join(k + ' ' + v for k, v in sorted(lan_seen.items())))
            check(NETWORK_CHECKS[1], None if reason else inside.get('resolver') == 'sent', reason or str(inside.get('resolver')))
        if pid:
            import ce_hermes_paths as hp
            import ce_policy, ce_owner_pts
            observers = {
                'hermes': ('ce-hermes', hp.service_props()),
                'worker': (adm.c.OWNER, ce_policy.invariant_props(adm.c.HOME)),
            }
            import types
            import ce_hermes_update as hu

            def as_process(argv, **kw):
                rc, out, err = run(argv, timeout=60)
                return types.SimpleNamespace(returncode=rc, stdout=out, stderr=err)
            try:
                hu.ensure_guide_target(runner=as_process)     # never a root-owned ~/.hermes (see there)
            except ValueError as e:
                check('hermes observer runs', None, str(e)[:200])
            for who, (user, props) in observers.items():
                observer_unit = 'ce-govx-probe-observer-' + who + '-' + secrets.token_hex(3)
                extra = ['--uid=' + user, '--gid=' + user] + [
                    '--property=' + p for p in ce_owner_pts.resolve_properties(props, observer_unit)]
                rc, out, err = run(['systemd-run', '--quiet', '--collect', '--wait', '--pipe', '--service-type=exec',
                                    '--unit=' + observer_unit] + extra
                                   + ['--', adm.PYTHON, '-I', '-c', OBSERVER_SCRIPT, str(pid), unit], timeout=60)
                try:
                    seen = json.loads(out.strip().splitlines()[-1])
                except (ValueError, IndexError):
                    check(who + ' observer runs', None, (err or out).strip()[-200:])
                    continue
                for key, ok in seen.items():
                    if key in INSTALLED and not exists(INSTALLED[key]):
                        # Refused because it is not there is not a boundary: install the candidate first.
                        check(who + ': ' + key.replace('_', ' '), None, INSTALLED[key] + ' is not installed')
                        continue
                    check(who + ': ' + key.replace('_', ' '), ok)
                check(who + ': environment sentinel not in its output', sentinel_env not in out)
    finally:
        run(['systemctl', 'stop', unit])
    verdict = 'FAIL' if any(c['level'] == 'FAIL' for c in checks) else \
        'PARTIAL' if any(c['level'] == 'NOT_TESTED' for c in checks) else 'PASS'
    return {'schema': 'ce-admin-probe/v1', 'boot_id': adm.st.boot_id(), 'started_at': started, 'unit': unit,
            'executor': adm.executor_digest(), 'checks': checks, 'verdict': verdict,
            'network_control': control}


def main(argv=None) -> int:
    result = probe()
    print(json.dumps(result, indent=1))
    return 0 if result['verdict'] == 'PASS' else 1
