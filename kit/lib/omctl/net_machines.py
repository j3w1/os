"""Fleet model: machines, transport links with reconnect backoff, snapshots.

Pure logic plus probe calls, shared with status rendering.
"""
import threading, time

from om_core import DEV_HOST, EDGE_HOST, WORKSTATIONS, _DEPLOY, local_time
from . import net_probes as probes

GATEWAY_ENABLED = bool(_DEPLOY['gateway']['enabled'])

UP, DEGRADED, DOWN, RECONNECTING, NOT_TESTED = 'UP', 'DEGRADED', 'DOWN', 'RECONNECTING', 'NOT_TESTED'
BACKOFF_BASE, BACKOFF_MAX = 5, 300
# Provider checks reach the network. Ordinary 30 s sweeps reuse the last answer;
# explicit checks bypass this interval.
AUTH_REFRESH_SECONDS = 600


class Link:
    """Transport health with exponential reconnect backoff. Self-healing is
    the retry loop itself: DOWN links keep probing, never require a restart."""

    def __init__(self, name):
        self.name, self.state = name, NOT_TESTED
        self.failures, self.next_try, self.last_change = 0, 0.0, 0.0
        self.detail = ''

    def due(self, now=None):
        return (now or time.monotonic()) >= self.next_try

    def record(self, ok, detail='', refused=False, now=None):
        now = now or time.monotonic()
        old = self.state
        if refused:
            self.state, self.failures, delay = NOT_TESTED, 0, BACKOFF_MAX
        elif ok:
            self.state, self.failures, delay = UP, 0, BACKOFF_BASE * 6
        else:
            self.failures += 1
            self.state = DOWN if self.failures >= 3 else RECONNECTING
            delay = min(BACKOFF_BASE * (2 ** min(self.failures, 6)), BACKOFF_MAX)
        self.detail = detail
        self.next_try = now + delay
        if self.state != old:
            self.last_change = now
        return old != self.state


class Machine:
    def __init__(self, name, kind, note=''):
        self.name, self.kind, self.note = name, kind, note
        self.link = Link(name)
        self.probes = {}
        if kind == 'local':
            self.probes['auth'] = probes.Probe('auth', probes.INFO, 'Checking provider authentication…')
        self._auth_checked = None
        self._auth_lock = threading.Lock()
        # Only mapping/freshness publication uses this lock, never slow probes.
        # Snapshot and auth workers must merge against the latest publication.
        self._probes_lock = threading.Lock()

    def auth_due(self):
        """Read cache freshness without waiting for an in-flight provider check."""
        with self._probes_lock:
            checked = self._auth_checked
            return checked is None or 'auth' not in self.probes or \
                time.monotonic() - checked >= AUTH_REFRESH_SECONDS

    def refresh_auth(self, force=False):
        """Serialize auth checks and cache their answers per fleet instance."""
        with self._auth_lock:
            if force or self.auth_due():
                result = probes.auth()
                # Publish a whole mapping: concurrent readers may be iterating its levels.
                with self._probes_lock:
                    self.probes = {**self.probes, 'auth': result}
                    self._auth_checked = time.monotonic()
            return self.probes['auth']

    def level(self):
        if self.link.state in (DOWN, RECONNECTING):
            return probes.FAIL if self.link.state == DOWN else probes.WARN
        worst = probes.OK
        for p in self.probes.values():
            if probes.LEVELS.get(p.level, 0) > probes.LEVELS[worst]:
                worst = p.level
        return worst


def _gateway_host():
    return EDGE_HOST if (GATEWAY_ENABLED and EDGE_HOST) else ''


def fleet():
    edge = _gateway_host()
    return {
        DEV_HOST: Machine(DEV_HOST, 'local', 'agents, builds, canaries, previews'),
        **({edge: Machine(edge, 'ssh', 'nginx / TLS / ingress')} if edge else {}),
        **{name.lower(): Machine(name.lower(), 'client', 'registered owner workstation over the tailnet')
           for name in WORKSTATIONS},
    }


def snapshot(machines, owner_context, deep=False, sudo=None):
    """Refresh probes for links that are due. Returns list of state-change events.

    `sudo` is the owner's sudo evidence, when the caller gathered it; see net_probes.context."""
    events = []
    ts = probes.tailscale()
    peers = (ts.data or {}).get('peers', {}) if ts.level == probes.OK else {}

    dev = machines[DEV_HOST]
    fresh = {'context': probes.context(sudo), 'tailscale': ts, 'doctor': probes.doctor(),
                  'projects-check': probes.projects_check(deep), 'projects': probes.projects(),
                  'tasks': probes.tasks(),
                  'orca': probes.orca(), 'orca-clients': probes.orca_clients(),
                  'lifecycle': probes.lifecycle(),
                  'dns': probes.dns(), 'internet': probes.internet(), 'agents': probes.agents(), 'resources': probes.resources(),
                  'previews': probes.previews()}
    # Merge after the slow probes finish, under the same publication lock as
    # auth; neither worker may overwrite the other's concurrent result. Publish
    # a whole mapping without mutating a reader's dict.
    with dev._probes_lock:
        dev.probes = {**dev.probes, **fresh}
    # Authentication is refreshed independently. A fleet sweep reads the last
    # publication and never waits on provider calls or the auth lock.
    if dev.link.record(True):
        events.append((DEV_HOST, dev.link.state, ''))

    edge_host = _gateway_host()
    edge = machines.get(edge_host) if edge_host else None
    if edge is not None and edge.link.due():
        p = probes.edge_checks()
        edge.probes['edge'] = p
        link_up = p.level != probes.FAIL or (p.data or {}).get('link') == 'up'
        if edge.link.record(link_up, p.summary, refused=p.level == probes.NA):
            events.append((edge_host, edge.link.state, p.summary))

    for name, workstation in machines.items():
        if workstation.kind != 'client' or not workstation.link.due():
            continue
        p = probes.workstation(name, peers)
        workstation.probes[name] = p
        if workstation.link.record(bool((p.data or {}).get('online')), p.summary, refused=p.level == probes.NA):
            events.append((name, workstation.link.state, p.summary))

    return events


def conditions(machines):
    """Flatten a snapshot into fleet conditions."""
    out = []
    dev = machines[DEV_HOST]
    auth = dev.probes.get('auth')
    if auth is not None and auth.level in (probes.WARN, probes.FAIL) and \
            (any(probes.auth_attention(row) for row in auth.rows) if auth.rows else True):
        out.append({'id': 'auth-unhealthy', 'machine': DEV_HOST, 'detail': auth.summary})
    orca = dev.probes.get('orca')
    if orca is not None and orca.data and orca.data.get('inspected'):
        active = orca.data.get('service', {}).get('ActiveState')
        errors = orca.data.get('errors', [])
        if active != 'active' and not errors:
            out.append({'id': 'orca-inactive', 'machine': DEV_HOST, 'detail': f'orca-serve {active}, policy clean'})
        if errors and active != 'active':
            out.append({'id': 'orca-drift-stopped', 'machine': DEV_HOST, 'detail': '; '.join(errors)[:300]})
        if errors and active == 'active':
            out.append({'id': 'orca-drift-running', 'machine': DEV_HOST, 'detail': '; '.join(errors)[:300]})
        pend = orca.data.get('pending_activation')
        if pend:
            out.append({'id': 'orca-pending-activation', 'machine': DEV_HOST,
                        'detail': 'staged ' + local_time(pend.get('staged_at')) + ' (generation ' + str(pend.get('generation')) + ')'})
        for w in orca.data.get('workspace_roots') or []:
            # Only raise this when content is actually stranded: an unused local default
            # says nothing about where a remote client creates worktrees.
            if not w['usable'] and w.get('in_use'):
                out.append({'id': 'orca-workspace-unwritable', 'machine': DEV_HOST,
                            'detail': w['path'] + ' (' + w['source'] + ')'})
    pv = dev.probes.get('previews')
    if pv is not None and pv.data:
        from om_core import utc_parse, iso_now
        for scope in ('local', 'edge'):
            for d in pv.data.get(scope, []):
                try:
                    if utc_parse(d['expires_at']) <= iso_now():
                        out.append({'id': f'preview-expired-{scope}', 'machine': DEV_HOST,
                                    'detail': d.get('id', '?')})
                        break
                except (KeyError, ValueError):
                    pass
    edge_host = _gateway_host()
    edge_machine = machines.get(edge_host) if edge_host else None
    edge = edge_machine.probes.get('edge') if edge_machine is not None else None
    if edge is not None and edge.data and edge.data.get('link') == 'up':
        checks = edge.data.get('checks', {})
        for timer, cid in (('tls-renewal', 'edge-timer-tls'), ('expiry', 'gateway-timer-expiry')):
            if checks.get(timer) not in (None, '0'):
                out.append({'id': cid, 'machine': edge_host, 'detail': 'gateway ' + timer + ' inactive'})
        if checks.get('nginx-active') not in (None, '0'):
            out.append({'id': 'edge-nginx-down', 'machine': edge_host, 'detail': 'nginx not active'})
    wd = dev.probes.get('projects-check')
    if wd is not None and isinstance(wd.data, dict):
        for f in wd.data.get('findings', []):
            if f['status'] == 'FAIL' and f['domain'] in ('layout', 'authority'):
                out.append({'id': 'workspace-violation', 'machine': DEV_HOST,
                            'detail': f"{f['id']}: {str(f['detail'])[:200]}"})
            elif f['id'] == 'orca-workspace-policy' and f['status'] == 'DRIFT':
                out.append({'id': 'workspace-policy-drift', 'machine': DEV_HOST,
                            'detail': str(f['detail'])[:200]})
            elif f['id'] == 'orca-invariant-policy' and f['status'] == 'FAIL':
                out.append({'id': 'workspace-policy-drift', 'machine': DEV_HOST,
                            'detail': str(f['detail'])[:200]})
    ws = dev.probes.get('projects')
    if ws is not None and ws.data:
        for r in ws.data:
            if r['state'] == 'MISSING':
                out.append({'id': 'workspace-missing-dir', 'machine': DEV_HOST, 'detail': r['repo']})
            elif 'REFUSED' in r['state'] or r['state'] == 'NONEMPTY / NOT GIT':
                out.append({'id': 'workspace-irregular', 'machine': DEV_HOST,
                            'detail': f"{r['repo']}: {r['state']}"})
    life = dev.probes.get('lifecycle')
    if life is not None and isinstance(life.data, dict) and life.data.get('release'):
        if life.data['release'].get('integrity') == 'FAIL':
            out.append({'id': 'kit-drift', 'machine': DEV_HOST, 'detail': '; '.join(life.data['release'].get('failures') or [])[:200] or life.summary})
    dnsp = dev.probes.get('dns')
    if dnsp is not None and dnsp.level == probes.FAIL:
        out.append({'id': 'dns-unhealthy', 'machine': DEV_HOST, 'detail': dnsp.summary})
    return out
