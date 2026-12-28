"""Read-only fleet probes. A refused inspection is NA (not tested), never a verdict."""
import json, os, pathlib, socket, subprocess

from ce_core import (EDGE_SSH, WORKSTATIONS, edge_call, edge_ssh_unavailable_for_root, edge_summary,
                     gateway_configured, HOME, INSTALLED, inspectable, local_time)
import ce_auth_registry as auth_registry

KITBIN = pathlib.Path(__file__).resolve().parents[2] / 'bin'


def plain_env():
    """The environment for a child whose output fleet probes capture and parse.

    Captured output is not a terminal, so omctl would print it plain anyway; this
    also holds when the owner's shell exports FORCE_COLOR, whose escape codes would
    corrupt parsed text or JSON."""
    env = dict(os.environ)
    env['NO_COLOR'] = '1'
    env.pop('FORCE_COLOR', None)
    env.pop('CLICOLOR_FORCE', None)
    return env


def capture(argv, timeout=20):
    """ce_core.capture, with the child told to print plain text and never read stdin."""
    try:
        p = subprocess.run(argv, check=False, text=True, timeout=timeout, env=plain_env(),
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        return p.returncode, p.stdout.strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, type(e).__name__ + ': ' + str(e)


def tool(name):
    """Sibling kit/bin executor (checkout or installed tree), else the installed tree.

    The fallback is the installed bin directory rather than /usr/local/bin, which
    holds one generated alias: probes must not depend on it existing.
    """
    p = KITBIN / name
    return str(p) if p.exists() else str(INSTALLED / 'bin' / name)


def ce(*argv):
    """The CE entry point, plus a command line the registry can parse.

    Every command fleet probes run goes through here and nothing else names a
    command executable. It is written as one call so the words can be checked: a
    test walks the probes for `ce(...)` and resolves each one through the same
    registry the entry point parses with.
    """
    return [tool('omctl'), *argv]


OK, WARN, FAIL, NA, INFO = 'OK', 'WARN', 'FAIL', 'NA', 'INFO'
LEVELS = {OK: 0, INFO: 0, NA: 1, WARN: 2, FAIL: 3}


class Probe:
    """One named observation: level, one-line summary, structured rows."""
    def __init__(self, name, level, summary, rows=None, data=None):
        self.name, self.level, self.summary = name, level, summary
        self.rows, self.data = rows or [], data

    def as_dict(self):
        return {'name': self.name, 'level': self.level, 'summary': self.summary, 'rows': self.rows}


def _run(args, timeout=30):
    rc, out = capture(args, timeout=timeout)
    return rc, out, not inspectable(rc, out)


def _json_cmd(name, args, timeout=30):
    rc, out, refused = _run(args, timeout)
    try:
        # Parse before classifying. A report that answered in JSON has answered, even
        # when it exited nonzero and quotes a bus refusal inside its own NOT_TESTED
        # rows — treating that as "not inspectable" discarded whole reports, hiding
        # every real FAIL in them the moment one probe was refused.
        return None, json.loads(out)
    except ValueError:
        pass
    if refused:
        return Probe(name, NA, 'not inspectable from this context'), None
    return Probe(name, FAIL, f'unparseable output (rc {rc}): ' + (out.splitlines() or [''])[0][:120]), None


def context(sudo=None):
    """This process's execution context, and whether it may act as the owner.

    NoNewPrivileges=0 and a non-root uid only make the owner *possible*. `sudo` is the
    evidence from `sudo_evidence()` when it has been gathered: UNAVAILABLE demotes the
    context to an observer, so a shell without sudo is never offered owner actions that
    fail at the sudo boundary, and AVAILABLE is shown as verified rather than assumed.
    """
    from ce_context import inspect
    d = inspect(os.getpid())
    mode = d.get('mode', 'UNKNOWN')
    possible = d.get('no_new_privileges') == 0 and d.get('euid') != 0
    state = (sudo.data or {}).get('state') if sudo is not None else None
    owner = possible and state != 'UNAVAILABLE'
    verified = owner and state == 'AVAILABLE'
    note = '' if not possible else (' · sudo verified' if verified else ' · sudo unavailable' if state == 'UNAVAILABLE'
                                     else ' · sudo not verified')
    return Probe('context', INFO if owner else NA, mode + note,
                 rows=[('euid', str(d.get('euid'))), ('nnp', str(d.get('no_new_privileges'))),
                       ('sudo', state or 'not tested')],
                 data={'owner': owner, 'mode': mode, 'sudo': state, 'sudo_verified': verified})


SUDO_STATES = ('AVAILABLE', 'UNAVAILABLE', 'NOT RUN', 'NOT VERIFIED')


def sudo_evidence():
    """A bounded `sudo -n true` through the supported context command. Nothing changes."""
    err, d = _json_cmd('sudo', ce('host', 'context', '--check-sudo', '--json'), timeout=20)
    if err:
        return Probe('sudo', NA, 'sudo not tested: ' + err.summary, data={'state': None})
    said = str((d or {}).get('sudo_probe') or '')
    state = next((s for s in SUDO_STATES if said.startswith(s)), None)
    level = OK if state == 'AVAILABLE' else NA if state in (None, 'NOT VERIFIED') else WARN
    return Probe('sudo', level, said or 'no sudo verdict reported', data={'state': state, 'detail': said})


def doctor(full=False, auth=False):
    args = ce('host', 'check', '--json') + (['--full'] if full else []) + (['--auth'] if auth else [])
    err, d = _json_cmd('doctor', args, timeout=180 if (full or auth) else 90)
    if err:
        return err
    rows = [(r['level'], r['check'], str(r['detail'])[:200]) for r in d['checks']]
    fails = sum(r['level'] == 'FAIL' for r in d['checks'])
    warns = sum(r['level'] == 'WARN' for r in d['checks'])
    nt = d.get('not_tested', 0)
    level = FAIL if fails else WARN if warns else NA if nt else OK
    return Probe('doctor', level, f'{fails} fail, {warns} warn, {nt} not tested', rows, d)


def projects():
    err, d = _json_cmd('projects', ce('projects', 'list', '--json'))
    if err:
        return err
    rows = [(r['state'], r['repo'], r['path']) for r in d]
    bad = [r for r in d if 'REFUSED' in r['state'] or r['state'] == 'NONEMPTY / NOT GIT']
    return Probe('projects', WARN if bad else OK, f'{len(d)} registered, {len(bad)} irregular', rows, d)


def projects_check(deep=False):
    err, d = _json_cmd('projects-check', ce('projects', 'check', '--json')
                       + (['--deep'] if deep else []), timeout=60)
    if err:
        return err
    findings = d.get('findings', []) if isinstance(d, dict) else []
    summary = d.get('summary', {}) if isinstance(d, dict) else {}
    rows = [('SUMMARY', domain, str(summary.get(domain, '?'))) for domain in ('layout', 'authority', 'runtime_policy')]
    rows += [(f['status'], f['id'], str(f['detail'])[:200]) for f in findings]
    # Only the layout and authority domains grade the report FAIL; drifted or
    # unknown runtime policy is a warning with its own repair, not a broken home.
    structural = [f for f in findings if f['status'] == 'FAIL' and f['domain'] in ('layout', 'authority')]
    attention = [f for f in findings if f['status'] in ('WARN', 'DRIFT', 'NOT_TESTED') or f['status'] == 'FAIL']
    level = FAIL if structural else (WARN if attention else OK)
    text = ' '.join(k[:6] + ':' + str(v) for k, v in summary.items() if k != 'advisory') or f'{len(structural)} violations'
    return Probe('projects-check', level, text, rows, d)


def orca():
    err, d = _json_cmd('orca', ce('host', 'orca', 'status', '--json'))
    if err:
        return err
    if not d['inspected']:
        return Probe('orca', NA, d.get('detail', 'not inspected'), data=d)
    active = d.get('service', {}).get('ActiveState')
    errors = d.get('errors', [])
    level = FAIL if errors else (OK if active == 'active' else WARN)
    rows = [('service', 'ActiveState', str(active))] + [('policy', 'violation', e) for e in errors]
    pend = d.get('pending_activation')
    summary = f'{active}; {len(errors)} policy errors'
    if pend:
        level = WARN if level == OK else level
        summary += '; policy staged, activation deferred'
        rows.append(('pending', 'activation staged ' + local_time(pend.get('staged_at')),
                     'sudo omctl host orca activate apply'))
    # A root the server can see is only the local-client default; a remote client's
    # hostSettingOverrides[host].defaultWorktreeLocation is authoritative and unreadable
    # here. Stranded content is observed evidence; an unused bad root is only a warning.
    roots = d.get('workspace_roots') or []
    stranded = [w for w in roots if not w['usable'] and w.get('in_use')]
    bad = [w for w in roots if not w['usable'] and not w.get('in_use')]
    # A default root no registered repo can fall back to is inert: it is worth a row so
    # nobody rediscovers it, but not a warning that outlives the fault it described.
    unusable = [w for w in bad if w['reachable']]
    inert = [w for w in bad if not w['reachable']]
    for w in stranded:
        level = FAIL
        rows.append(('workspace', w['path'] + ' (' + w['source'] + ')', 'content outside the approved worktree layout'))
    for w in unusable:
        level = WARN if level == OK else level
        rows.append(('workspace', w['path'] + ' (' + w['source'] + ')', 'a repo with no worktree base would fall back here'))
    for w in inert:
        rows.append(('workspace', w['path'] + ' (' + w['source'] + ')', 'inert local default; no repo falls back to it'))
    if stranded:
        summary += '; workspace content stranded'
    elif unusable:
        summary += '; local workspace default unusable'
    return Probe('orca', level, summary, rows, d)


def orca_clients():
    rc, out, refused = _run(['ss', '-H', '-tn', 'state', 'established', '( sport = :6768 )'])
    if refused:
        return Probe('orca-clients', NA, 'not inspectable')
    peers = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 4:
            peer = parts[-1].rsplit(':', 1)[0]
            peers[peer] = peers.get(peer, 0) + 1
    rows = [('client', ip, f'{n} connection(s)') for ip, n in sorted(peers.items())]
    return Probe('orca-clients', INFO, f'{sum(peers.values())} connection(s) from {len(peers)} peer(s)', rows, peers)


def lifecycle():
    """The update lifecycle dashboard, from the same model the CLI prints."""
    err, d = _json_cmd('lifecycle', ce('host', 'update', 'status', '--json'), timeout=120)
    if err:
        return err
    m = d.get('data') if isinstance(d, dict) else None
    if not isinstance(m, dict) or 'release' not in m:
        return Probe('lifecycle', FAIL, 'unexpected status model', data=m)
    r, c, p, mt, tx = m['release'], m['config'], m['policy'], m['maintenance'], m.get('transaction') or {}
    state = r.get('source_state')
    rows = [('release', str(r.get('installed') or '?') + (' -> ' + str(r['checkout']) if state == 'CHECKOUT_NEWER' else ''),
             'READY' if state == 'CHECKOUT_NEWER' else 'installed' if state == 'CURRENT'
             else str(state or '?').lower().replace('_', ' ')),
            ('integrity', r.get('integrity', '?'), '; '.join(r.get('failures') or [])[:80]),
            ('config', 'reconciled' if c.get('reconciled') else 'NOT_TESTED' if c.get('reconciled') is None else 'drifted',
             ', '.join(c.get('drifted') or [])[:80]),
            ('policy', str(p.get('state')), 'disk ' + str(p.get('disk') or '-') + ' / running ' + str(p.get('running') or 'unknown')),
            ('maintenance', mt.get('machine_lock', {}).get('status', '?'),
             ('candidate pins pending review' if mt.get('release_review_pending')
              else str((mt.get('last') or {}).get('phase') or 'none'))
             + ('; not comparable: ' + ', '.join(mt['machine_lock']['unreadable'][:3])
                if mt.get('machine_lock', {}).get('unreadable') else '')),
            ('transaction', tx.get('status', 'none'), str(tx.get('phase') or ''))]
    if mt.get('reboot_pending'):
        rows.append(('reboot', 'pending', 'a new kernel is installed; reboot when convenient'))
    integrity_bad = r.get('integrity') == 'FAIL'
    level = FAIL if integrity_bad or tx.get('status') == 'failed' else (WARN if d.get('status') == 'warn' or d.get('exit_code') else OK)
    summary = ('release ' + str(r.get('installed') or '?')
               + (' (update available)' if state == 'CHECKOUT_NEWER'
                  else '' if state in ('CURRENT', None) else ' (' + str(state).lower().replace('_', ' ') + ')')
               + '; policy ' + str(p.get('state')).lower().replace('_', ' ')
               + ('; reboot pending' if mt.get('reboot_pending') else ''))
    return Probe('lifecycle', level, summary, rows, m)


def dns():
    err, d = _json_cmd('dns', ce('link', 'dns', 'check', '--json'), timeout=60)
    if err:
        return err
    if not isinstance(d, dict) or 'dns_queries' not in d:
        return Probe('dns', FAIL, 'unexpected DNS check payload', data=d)
    queries = d['dns_queries']
    default_ok = d['default_healthy']
    unhealthy = [q for q in queries if not q.get('healthy')]
    rows = [(('ok' if q.get('healthy') else 'bad'), f"{q.get('name', '')} {q.get('type', '')}", q.get('server') or 'default') for q in queries]
    level = FAIL if not default_ok else (WARN if unhealthy else OK)
    summary = 'default resolver UNHEALTHY' if not default_ok else \
        (f'{len(unhealthy)} of {len(queries)} probe queries unhealthy' if unhealthy else 'all resolvers healthy')
    return Probe('dns', level, summary, rows, d)


def tailscale():
    err, d = _json_cmd('tailscale', ['tailscale', 'status', '--json'], timeout=15)
    if err:
        return err
    from ce_tailnet import parse_status
    try:
        parsed = parse_status(json.dumps(d))
    except (TypeError, ValueError):
        return Probe('tailscale', FAIL, 'malformed Tailscale status JSON')
    peers = parsed['peers']
    rows = [('online' if v['online'] else 'offline', k, ','.join(v['ips'][:1]) + f" {v['os']}") for k, v in sorted(peers.items())]
    self_ip = (parsed['self_ips'] or [''])[0]
    return Probe('tailscale', OK if parsed['backend_state'] == 'Running' else FAIL,
                 f"{parsed['backend_state']}; {sum(v['online'] for v in peers.values())}/{len(peers)} peers online",
                 rows, {'peers': peers, 'self': self_ip})


def internet():
    """Dev's outbound HTTPS, not the public internet → edge ingress path."""
    refused = False
    for host in ('archlinux.org', 'www.kernel.org'):
        rc, out, blocked = _run(['curl', '--fail', '--silent', '--connect-timeout', '3',
                                 '--max-time', '5', '--output', '/dev/null', 'https://' + host], timeout=8)
        if rc == 0:
            return Probe('internet', OK, 'dev outbound HTTPS reachable (' + host + ')')
        if rc == 127 and 'FileNotFoundError' in out:
            return Probe('internet', NA, 'dev outbound HTTPS not inspectable (curl unavailable)')
        refused |= blocked
    return Probe('internet', NA if refused else WARN,
                 'dev outbound HTTPS not inspectable from this context' if refused else
                 'dev outbound HTTPS not verified (both endpoints failed)')


def previews():
    if not gateway_configured():
        return Probe('previews', INFO, 'not configured', [], {'local': [], 'edge': []})
    rc, out, refused = _run(ce('preview', 'list'), timeout=90)
    if refused:
        return Probe('previews', NA, 'not inspectable from this context')
    local, edge, current, unavailable = [], [], None, ''
    for line in out.splitlines():
        if line.strip() == 'LOCAL':
            current = local
        elif line.strip() == 'EDGE':
            current = edge
        elif line.startswith('EDGE-UNAVAILABLE'):
            current, unavailable = None, line.split(' ', 1)[1] if ' ' in line else 'edge not listed'
        elif current is not None and line.strip().startswith('{'):
            try:
                current.append(json.loads(line))
            except ValueError:
                pass
    rows = [('local', d.get('id', '?'), d.get('expires_at', '')) for d in local] + \
           [('edge', d.get('id', '?'), d.get('expires_at', '')) for d in edge]
    if rc:
        # Half an answer is still evidence. Reporting only the failure threw away
        # the local previews that were listed, and with them the one half an owner
        # can still act on.
        why = unavailable or (out.splitlines() or [''])[-1][:160]
        return Probe('previews', WARN, f'{len(local)} local listed; edge not listed: ' + why,
                     rows, {'local': local, 'edge': edge, 'edge_unavailable': why})
    return Probe('previews', INFO, f'{len(local)} local, {len(edge)} edge', rows, {'local': local, 'edge': edge})


def tasks():
    """(repo, task, branch) for every task worktree, with the branch Git reports.

    data carries the same rows as dicts with the working state: clean, dirty (with the
    number of changed paths) or uninspectable when Git could not answer here."""
    rows, data = [], []
    root = HOME / 'worktrees'
    if root.is_dir():
        for repo in sorted(p for p in root.iterdir() if p.is_dir()):
            for task in sorted(p for p in repo.iterdir() if p.is_dir()):
                branch, state, changes = '?', 'uninspectable', None
                if (task / '.git').exists():
                    rc, out = capture(['git', '-C', str(task), 'symbolic-ref', '--short', '-q', 'HEAD'])
                    branch = out.strip() if rc == 0 and out.strip() else '(detached)' if rc == 1 else '?'
                    # A root fleet report must not replace the owner's index during a status refresh.
                    rc, out = capture(['git', '-C', str(task), '--no-optional-locks', 'status', '--porcelain'],
                                      timeout=15)
                    if rc == 0:
                        changes = len([l for l in out.splitlines() if l.strip()])
                        state = 'dirty' if changes else 'clean'
                rows.append((repo.name, task.name, branch))
                data.append({'repo': repo.name, 'task': task.name, 'branch': branch, 'state': state,
                             'changes': changes})
    dirty = sum(d['state'] == 'dirty' for d in data)
    return Probe('tasks', INFO, f'{len(rows)} task worktree(s), {dirty} dirty', rows, data)


def agents():
    rc, out, refused = _run(['systemctl', 'list-units', 'ce-agent-*.service', 'ce-admin-*.service',
                             '--no-legend', '--no-pager'])
    if refused:
        return Probe('agents', NA, 'not inspectable')
    units = [l.split()[0] for l in out.splitlines() if l.strip()]
    admin = [u for u in units if u.startswith('ce-admin-')]
    rows = [('ADMIN' if u.startswith('ce-admin-') else 'worker', u, '') for u in units]
    # A live admin agent is unconfined by design; surface it, never hide it.
    summary = f'{len(units) - len(admin)} worker(s)' + (f', {len(admin)} ADMIN agent(s) with owner privilege' if admin else '')
    return Probe('agents', WARN if admin else INFO, summary, rows, units)


def admin_sessions(limit=20):
    path = HOME / '.local/state/ce-dev/reports/admin-agent-sessions.jsonl'
    if not path.exists():
        return Probe('admin-sessions', INFO, 'no admin agent sessions recorded')
    rows = []
    for line in path.read_text().splitlines()[-limit:]:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        rows.append((d.get('event', '?'), local_time(d.get('ts')),
                     f"{d.get('repo', '')} {d.get('tool', '')} {d.get('unit', '')}"))
    return Probe('admin-sessions', INFO, f'{len(rows)} recent record(s)', rows)


def _ssh_identity(host) -> bool:
    """Whether this context can read an SSH client entry for `host` (sandboxes hide ~/.ssh)."""
    try:
        cfg = HOME / '.ssh/config'
        lines = cfg.read_text().splitlines() if cfg.is_file() else []
    except OSError:
        return False
    return any(line.split()[0].lower() == 'host' and host in line.split()[1:]
               for line in lines if line.split())


EDGE_SSH_CONFIG = pathlib.Path('/etc/ce-edge/client.conf')


def _gateway_identity_readable() -> bool:
    """Whether this context can read the configured gateway SSH entry and its IdentityFile (never reads key content)."""
    import ce_admin_setup
    try:
        if not EDGE_SSH_CONFIG.is_file():
            return False
        found = ce_admin_setup.ssh_host(EDGE_SSH_CONFIG.read_text(encoding='utf-8'), EDGE_SSH[-1])
    except (OSError, UnicodeDecodeError, ce_admin_setup.Skip):
        return False
    identity = found.get('identityfile')
    if not identity:
        return False
    path = (HOME / identity[2:]) if identity.startswith('~/') else pathlib.Path(identity)
    try:
        return path.is_file() and os.access(path, os.R_OK)
    except OSError:
        return False


def edge_checks():
    if not gateway_configured():
        return Probe('edge', INFO, 'not configured', data={'link': 'unconfigured'})
    reason = edge_ssh_unavailable_for_root('omctl net status')
    if reason:
        return Probe('edge', NA, reason)
    try:
        checks = edge_summary(edge_call)['checks']
    except OSError:
        return Probe('edge', NA, 'gateway status unavailable')
    except ValueError:
        if not _gateway_identity_readable():
            return Probe('edge', NA, 'gateway status unavailable')
        return Probe('edge', FAIL, 'the gateway did not answer', data={'link': 'down'})
    vals = {key: None if rc is None else str(rc) for key, rc in checks.items()}
    rows = [('unknown' if v is None else 'pass' if v == '0' else 'fail', k, '') for k, v in vals.items()]
    level = FAIL if '1' in vals.values() else NA if None in vals.values() else OK
    return Probe('edge', level, 'gateway observations', rows, {'link': 'up', 'checks': vals})


def workstation(name, peers=None):
    """Observe tailnet state and TCP/22 only; never authenticate to a workstation."""
    name = name.lower()
    info = (peers or {}).get(name, {})
    ip = (info.get('ips') or [None])[0]
    known = isinstance(info.get('online'), bool) and (not info['online'] or bool(ip))
    online = info['online'] if known else None
    tailnet = 'online' if online else 'offline' if known else 'untested'
    reachable = 'untested'
    if online:
        try:
            with socket.create_connection((ip, 22), timeout=3):
                reachable = 'reachable'
        except OSError:
            reachable = 'unreachable'
    level = NA if not known else OK if reachable == 'reachable' else WARN
    rows = [('tailnet', tailnet, ip or 'not observed'),
            ('TCP/22', reachable, 'observed address only; no SSH authentication')]
    return Probe(name, level, 'tailnet ' + tailnet + '; TCP/22 ' + reachable,
                 rows, {'ip': ip, 'online': online, 'tcp22': reachable})


def workstation_probe(peers=None):
    if not WORKSTATIONS:
        return Probe('workstation', NA, 'no registered workstation', [], {})
    name = WORKSTATIONS[0].lower()
    info = (peers or {}).get(name, {})
    ip = (info.get('ips') or [None])[0]
    if not ip:
        return Probe(name, NA, 'no observed peer address, ssh untested', [],
                     {'ip': None, 'online': info.get('online'), 'ssh': 'untested', 'hostname': ''})
    rows = [('tailnet', 'online' if info.get('online') else 'offline/unknown', ip)]
    ssh_state = 'closed'
    if info.get('online'):
        try:
            with socket.create_connection((ip, 22), timeout=3):
                ssh_state = 'open'
        except OSError:
            ssh_state = 'closed'
    rows.append(('ssh', 'port 22 ' + ssh_state, 'run Enable-WorkstationSSHServer.ps1 on the workstation to enable' if ssh_state == 'closed' else ''))
    hostname = ''
    if ssh_state == 'open' and not _ssh_identity(name):
        rows.append(('acceptance', f'ssh {name} hostname → not tested (no SSH identity readable from this context)', ''))
    elif ssh_state == 'open':
        rc, out, _ = _run(['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5', name, 'hostname'], timeout=15)
        hostname = out.strip() if rc == 0 else ''
        rows.append(('acceptance', f'ssh {name} hostname → ' + (hostname or 'FAILED'), ''))
    level = OK if info.get('online') else WARN
    return Probe(name, level, ('online' if info.get('online') else 'offline') + f', ssh {ssh_state}',
                 rows, {'ip': ip, 'online': bool(info.get('online')), 'ssh': ssh_state, 'hostname': hostname})


def auth_level(row):
    """One live row's severity.

    Proven required faults fail (including policy/tool blocks); optional faults and
    unknown/outage states warn. Non-applicable providers and NOT_TESTED rows
    with no verification path in this context stay neutral.
    """
    if not row['applicable']:
        return NA
    if row['healthy']:
        return OK
    if row['state'] == auth_registry.NOT_TESTED and not row.get('verifiable', True):
        return NA
    faults = (*auth_registry.REPAIRABLE, auth_registry.POLICY_DENIED, auth_registry.BLOCKED)
    return FAIL if row['required'] and row['state'] in faults else WARN


def auth_attention(row):
    """Flag repairable/required faults and unknown answers that can be verified."""
    if not row['applicable'] or row['healthy']:
        return False
    state = row['state']
    return state in auth_registry.REPAIRABLE or \
        row['required'] and state in (auth_registry.POLICY_DENIED, auth_registry.BLOCKED) or \
        row.get('verifiable', True) and state in (auth_registry.UNREACHABLE, auth_registry.NOT_TESTED)


def auth():
    # The providers run sequentially, each bounded at 20 s; allow the full registry
    # to answer. Nonzero exit status still carries a valid live check envelope.
    err, envelope = _json_cmd('auth', ce('auth', 'check', '--json'), timeout=300)
    data = envelope.get('data') if isinstance(envelope, dict) else None
    rows = data.get('providers') if isinstance(data, dict) else None
    summary = data.get('summary') if isinstance(data, dict) else None
    words = ('id', 'title', 'state', 'identity', 'method', 'detail')
    flags = ('applicable', 'required', 'healthy')
    if err or not isinstance(data, dict) or data.get('schema') != auth_registry.CHECK_SCHEMA or \
            not isinstance(rows, list) or not isinstance(summary, dict) or \
            not all(isinstance(r, dict) and all(isinstance(r.get(k), str) for k in words)
                    and all(isinstance(r.get(k), bool) for k in flags)
                    and isinstance(r.get('verifiable', True), bool)
                    and r['state'] in auth_registry.STATES for r in rows) or \
            not all(isinstance(summary.get(k), int) for k in ('applicable', 'healthy')) or \
            not isinstance(summary.get('required_unhealthy'), list):
        return Probe('auth', NA, 'not inspectable from this context')
    applicable = [r for r in rows if r['applicable']]
    levels = [auth_level(r) for r in applicable]
    neutral = [r['id'] for r in rows if auth_level(r) == NA]
    required_unhealthy = any(provider not in neutral for provider in summary['required_unhealthy'])
    level = FAIL if FAIL in levels else WARN if WARN in levels or required_unhealthy else OK
    verifiable = [r for r in applicable if r.get('verifiable', True)]
    count = sum(r['healthy'] for r in verifiable)
    detail = f'{count} / {len(verifiable)} verifiable providers healthy'
    if len(applicable) != len(verifiable):
        detail += f' · {len(applicable) - len(verifiable)} not verifiable here'
    return Probe('auth', level, detail, rows, data)


def resources():
    rc, out, refused = _run(['systemctl', 'show', 'ce-workloads.slice', '-p', 'MemoryCurrent', '-p', 'MemoryHigh', '-p', 'MemoryMax'])
    if refused or rc:
        return Probe('resources', NA, 'not inspectable')
    vals = dict(l.split('=', 1) for l in out.splitlines() if '=' in l)
    def gib(v):
        return f'{int(v)/2**30:.1f}G' if v.isdigit() else v
    return Probe('resources', INFO, ' '.join(f'{k}={gib(v)}' for k, v in vals.items()), data=vals)
