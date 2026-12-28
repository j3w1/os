"""`omctl host rebuild status`: how far this machine is from a finished rebuild.

Every stage from an empty VM to a working machine, for this machine's role, each read from the
machine itself and never assumed:

  done             a probe on this machine proved it
  pending          a probe proved it is not done yet; `next` is the exact command or step
  owner            only the owner can do or confirm it (ESXi, router, keys, logins, pairing)
  not-inspectable  the probe was refused here (root-only, another host, a confined context)
  info             nothing to do, said so the list is complete

Read-only. The order follows docs/build/REBUILD.md.
`next` at the top is the first stage that is not done. Exit 0 only when nothing is pending or
not-inspectable.
"""
from __future__ import annotations

import argparse, json, os, pathlib, platform

from om_core import (DOMAIN, HOME, HOSTS, INSTALLED, PUBLIC_IPV4, ROLE_SPEC, VAR, WORKSTATIONS, capture, config,
                     inspectable, role_of_host)

DONE, PENDING, OWNER, UNKNOWN, INFO = 'done', 'pending', 'owner', 'not-inspectable', 'info'
ROLES = ('dev',)
DOCS = {'dev': 'docs/build/REBUILD.md'}


def stage(sid, title, state, evidence='', next_='', doc=''):
    return {'id': sid, 'title': title, 'state': state, 'evidence': evidence, 'next': next_, 'doc': doc}


def _probe(sid, title, fn, doc=''):
    """Run one stage probe; a refused or failing probe is not-inspectable, never done."""
    try:
        return fn()
    except PermissionError as e:
        return stage(sid, title, UNKNOWN, 'needs root here (' + str(e.filename or e) + '); run with sudo', '', doc)
    except Exception as e:          # a timeout, a crash in a probe: not inspectable, never a traceback
        return stage(sid, title, UNKNOWN, type(e).__name__ + ': ' + str(e)[:160], '', doc)


def _exists(path) -> bool:
    """Whether a path exists; a permission error is raised (not inspectable), never read as absent."""
    try:
        os.stat(path)
        return True
    except FileNotFoundError:
        return False


def _enabled(unit):
    rc, out = capture(['systemctl', 'is-enabled', unit])
    if not inspectable(rc, out):
        raise ValueError('systemctl is not answering here')
    return rc == 0 and out.strip() in ('enabled', 'static', 'alias')


def _active(unit):
    rc, out = capture(['systemctl', 'is-active', unit])
    if not inspectable(rc, out):
        raise ValueError('systemctl is not answering here')
    return out.strip() == 'active'


# ---------- stages every role has ----------

def vm(role):
    def check():
        from om_core import visible_memory_gib
        spec = ROLE_SPEC[role]
        cpus, mem = os.cpu_count(), visible_memory_gib()
        ok = cpus == spec['vcpu'] and mem >= spec['ram_gib'] * 0.9
        return stage('vm', 'VM created as specified', DONE if ok else PENDING,
                     f'{cpus} vCPU and {mem:.1f} GiB visible; expected {spec["vcpu"]} vCPU and {spec["ram_gib"]} GiB '
                     '(disk, controller and reservation are the owner\'s to confirm in ESXi)',
                     '' if ok else 'Correct the VM in the ESXi Host Client', 'docs/build/ESXI-ARCH.md')
    return _probe('vm', 'VM created as specified', check, 'docs/build/ESXI-ARCH.md')


def arch(role):
    def check():
        import om_preflight
        rows = {r['check']: r for r in om_preflight.checks(role, offline=True)}
        wanted = ('hostname', 'distribution', 'owner', 'efi', 'swap')
        bad = [k for k in wanted if rows[k]['status'] != 'PASS']
        lts = platform.release().endswith('-lts')
        if not lts:
            bad.append('kernel ' + platform.release() + ' (want linux-lts)')
        return stage('arch', 'Arch installed for this role', PENDING if bad else DONE,
                     'checked ' + ', '.join(wanted) + ', kernel' + ('; not yet: ' + ', '.join(bad) if bad else ''),
                     'correct the listed installation requirements' if bad else '',
                     'docs/build/ESXI-ARCH.md')
    return _probe('arch', 'Arch installed for this role', check, 'docs/build/ESXI-ARCH.md')


def lan(role):
    def check():
        import om_preflight
        row = next(r for r in om_preflight.checks(role, offline=True) if r['check'] == 'lan-address')
        state = {'PASS': DONE, 'NOT_TESTED': OWNER}.get(row['status'], PENDING)
        detail = 'has its reserved address' if state == DONE else row['detail']
        return stage('lan-address', 'LAN address reserved', state, detail,
                     '' if state == DONE else 'Router DHCP reservation for ' + HOSTS[role], DOCS[role])
    return _probe('lan-address', 'LAN address reserved', check, DOCS[role])


def services(role):
    def check():
        from om_install import BASE_SERVICES
        off = [u for u in BASE_SERVICES if not _enabled(u)]
        return stage('services', 'Always-on services enabled', PENDING if off else DONE,
                     'not enabled: ' + ', '.join(off) if off else ', '.join(BASE_SERVICES) + ' enabled',
                     'sudo systemctl enable --now ' + ' '.join(off) if off else '', DOCS[role])
    return _probe('services', 'Always-on services enabled', check, DOCS[role])


def tailnet(role):
    def check():
        from om_tailnet import parse_status
        rc, out = capture(['tailscale', 'status', '--json'], timeout=20)
        if not inspectable(rc, out):
            raise ValueError('tailscale is not answering here')
        state = parse_status(out)['backend_state'] if rc == 0 else 'NoState'
        ok = state == 'Running' and pathlib.Path('/sys/class/net/tailscale0').exists()
        return stage('tailnet', 'Joined the tailnet', DONE if ok else PENDING, 'Tailscale backend: ' + state,
                     '' if ok else 'sudo tailscale up --hostname=' + HOSTS[role]
                     + ' --accept-dns=false --accept-routes=false --ssh=false', DOCS[role])
    return _probe('tailnet', 'Joined the tailnet', check, DOCS[role])


def workstation_key(role):
    # Preserve the default stage id for existing readers. The check covers
    # every registered workstation and never infers key ownership from comments.
    stage_id = (WORKSTATIONS[0].lower() if WORKSTATIONS else 'workstation') + '-ssh'

    def check():
        keys = HOME / '.ssh/authorized_keys'
        lines = [l for l in keys.read_text().splitlines() if l.strip() and not l.startswith('#')] if keys.is_file() else []
        return stage(stage_id, 'Workstation SSH keys authorized', OWNER if lines else PENDING,
                     str(len(lines)) + ' key(s) in ~/.ssh/authorized_keys; independently confirm a distinct key and interactive login for each registered workstation (' + ', '.join(WORKSTATIONS) + ')',
                     'from your workstation: enroll its destination public key and prove a key-only interactive login' if not lines else '',
                     'docs/run/SSH.md')
    return _probe(stage_id, 'Workstation SSH keys authorized', check, 'docs/run/SSH.md')


def foundation(role, seen=None):
    """`seen`, when given, keeps the --missing answer for the readiness report."""
    def check():
        import om_kit, om_machine_update
        rel = om_kit.installed_release()
        if rel['state'] != 'ok':
            return stage('foundation', 'Foundation: packages, the kit and the pinned tools', PENDING,
                         'no installed release (' + rel['state'] + ')',
                         'sudo bash ' + ('/root/om-bootstrap/os' if role == 'dev' else '~/dev/os')
                         + '/install.sh ' + role + ' foundation', DOCS[role])
        found = om_machine_update.missing_components(pathlib.Path(INSTALLED), role)
        if seen is not None:
            seen.update(found)
        gaps = found['packages'] + found['tools'] + found['conflicts'] + found['not_inspectable']
        return stage('foundation', 'Foundation: packages, the kit and the pinned tools', PENDING if gaps else DONE,
                     'installed release ' + str(rel['version']) + ('; missing: ' + ', '.join(gaps)[:200] if gaps else ''),
                     'sudo omctl host update apply --missing' if gaps else '', DOCS[role])
    return _probe('foundation', 'Foundation: packages, the kit and the pinned tools', check, DOCS[role])


def access(role):
    """The live policy decides, not only the record: a machine committed before the record existed
    still has its firewall table and SSH policy, which only root can read."""
    title = 'Key-only SSH and the OS firewall committed'

    def check():
        record = VAR / 'access-transaction/transaction.json'
        state = json.loads(record.read_text()).get('state') if _exists(record) else None
        if state == 'COMMITTED':
            return stage('access', title, DONE, 'access transaction committed', '', DOCS[role])
        if state == 'ARMED':
            return stage('access', title, PENDING, 'an access test is armed and will roll back',
                         'sudo omctl link access ' + role + ' commit --nonce NONCE apply', DOCS[role])
        if os.geteuid() != 0:
            return stage('access', title, UNKNOWN, 'no committed record; the live firewall and SSH policy need root to read',
                         'sudo omctl host rebuild status', DOCS[role])
        from om_policy import sshd_violations
        fw = capture([str(INSTALLED / 'bin/om-firewall-check'), role], timeout=30)
        rc, sshd = capture(['/usr/bin/sshd', '-T'], timeout=30)
        ok = fw[0] == 0 and rc == 0 and not sshd_violations(sshd)
        return stage('access', title, DONE if ok else PENDING,
                     'live firewall table and SSH policy ' + ('match the kit' if ok else 'do not match the kit: ' + fw[1][:120]),
                     '' if ok else 'sudo omctl link access ' + role + ' plan', DOCS[role])
    return _probe('access', title, check, DOCS[role])


# ---------- dev ----------

def home_disk():
    def check():
        from om_system import home_verified, ROLLBACK
        ok, detail = home_verified()
        if not ok:
            return stage('home', 'The 620-GiB /home disk', PENDING, detail or 'not mounted',
                         'sudo bash /root/om-bootstrap/os/install.sh dev home /dev/sdb', 'docs/build/REBUILD.md')
        left = _exists(ROLLBACK)
        return stage('home', 'The 620-GiB /home disk', PENDING if left else DONE,
                     detail + ('; the rollback copy is still there' if left else '; finalized'),
                     'sudo omctl host disk finalize apply' if left else '', 'docs/build/REBUILD.md')
    return _probe('home', 'The 620-GiB /home disk', check, 'docs/build/REBUILD.md')


def logins():
    import om_auth_registry as auth
    payload = auth.check()
    healthy = not payload['summary']['required_unhealthy']
    return stage('logins', 'Provider logins', DONE if healthy else OWNER,
                 '; '.join(r['title'] + ': ' + r['state'] for r in payload['providers']),
                 '' if healthy else 'omctl auth heal', 'docs/agents/PROVIDERS.md')


def repos():
    def check():
        import om_project_create
        empty = [r for r in config()['repos'] if not om_project_create.cloned(HOME / 'dev' / r)]
        return stage('repos', 'Every registered project cloned (os too)', PENDING if empty else DONE,
                     'not cloned: ' + ', '.join(empty) if empty else str(len(config()['repos'])) + ' projects cloned',
                     'omctl projects clone --all apply' if empty else '', 'docs/build/REBUILD.md')
    return _probe('repos', 'Every registered project cloned (os too)', check, 'docs/build/REBUILD.md')


def worker_test():
    def check():
        from om_doctor import standalone_acceptance
        level, detail = standalone_acceptance()
        return stage('worker-test', 'Worker boundary tested on this boot', DONE if level == 'PASS' else PENDING, detail,
                     '' if level == 'PASS' else f'omctl agents test {DOMAIN} apply', 'docs/build/REBUILD.md')
    return _probe('worker-test', 'Worker boundary tested on this boot', check, 'docs/build/REBUILD.md')


def orca():
    def started():
        up = _active('orca-serve.service')
        return stage('orca', 'Orca started', DONE if up else PENDING, 'orca-serve.service ' + ('active' if up else 'not active'),
                     '' if up else 'sudo omctl host orca start apply', 'docs/agents/ORCA.md')
    out = [_probe('orca', 'Orca started', started, 'docs/agents/ORCA.md'),
           stage('orca-paired', 'Registered workstations and phone paired with Orca', OWNER, 'pairing lives on the clients',
                 'omctl host orca pair desktop', 'docs/agents/ORCA.md')]

    def repos_in_orca():
        import om_orca
        plan = om_orca.repos_plan()
        todo = plan['add'] + [f['path'] for f in plan['fix']]
        return stage('orca-repos', 'Projects added to Orca with their worktree base', PENDING if todo else DONE,
                     'to add or fix: ' + ', '.join(map(str, todo)) if todo else 'every cloned project is in Orca',
                     'omctl host orca repos apply' if todo else '', 'docs/agents/ORCA.md')

    def skills():
        rc, raw = capture(['orca-ide', 'skills', 'installed', '--json'], timeout=60)
        if rc or not inspectable(rc, raw):
            raise ValueError('orca-ide skills installed did not answer')
        names = {s.get('name') for s in json.loads(raw)['result']['skills']}
        missing = [s for s in ('orca-cli', 'orchestration') if s not in names]
        return stage('orca-skills', 'Orca skills installed', PENDING if missing else DONE,
                     'missing: ' + ', '.join(missing) if missing else 'orca-cli and orchestration installed',
                     'omctl host orca skills apply' if missing else '', 'docs/agents/ORCA.md')
    out.append(_probe('orca-repos', 'Projects added to Orca with their worktree base', repos_in_orca, 'docs/agents/ORCA.md'))
    out.append(_probe('orca-skills', 'Orca skills installed', skills, 'docs/agents/ORCA.md'))
    return out


def hermes():
    def started():
        up = _active('om-hermes.service')
        return stage('hermes', 'OM Hermes started', DONE if up else PENDING, 'om-hermes.service ' + ('active' if up else 'not active'),
                     '' if up else 'sudo omctl host hermes start apply', 'docs/agents/HERMES.md')
    return [_probe('hermes', 'OM Hermes started', started, 'docs/agents/HERMES.md'),
            stage('hermes-state', 'OM Hermes memory and history restored', OWNER,
                  'needs the off-machine age identity; Codex sign-in and the Telegram bot token are redone by hand',
                  'sudo omctl host hermes recover apply', 'docs/agents/HERMES.md')]


# ---------- edge ----------

# ---------- setup and sign-in readiness (not installation) ----------
# What only the owner can do after installing. Absent credentials remain pending on a fresh
# machine. Existing credentials need the registry's live answer; presence never proves ready.
# None of this ever makes software installation incomplete.

def _file(path):
    return lambda: (DONE if _exists(path) else PENDING, str(path) + (' present' if _exists(path) else ' absent'))


def _recipient():
    import om_hermes_paths as hp
    return (DONE, 'set') if hp.read_settings()['age_recipient'] else (PENDING, 'not set')


def _telegram_token():
    import om_hermes_paths as hp
    return (DONE, 'the bot token is stored') if _exists(hp.TELEGRAM_ENV) else (PENDING, 'no bot token stored')


def _deploy_key():
    import om_hermes_paths as hp
    if not _exists(hp.DEPLOY_KEY):
        return PENDING, 'no deploy key yet'
    # Registration is proven only by reaching the repository with it, which the preserve plan does.
    return OWNER, 'the key exists; `sudo omctl host hermes preserve` proves GitHub accepts it'


def _hermes(rel):
    import om_hermes_paths as hp
    return _file(hp.HERMES_HOME / rel)


def _browser_profile():
    import om_browser
    import om_settings
    state = om_browser.profile_state()
    user = om_settings.core_snapshot()['linux_user']
    return (DONE, f'the {user} profile carries the OS marker') if state == 'ce' else (PENDING, 'profile ' + state)


def _auth_setup(provider):
    import om_auth_registry as auth
    # No provider CLI (notably Neon browser login) is reached on a fresh machine.
    if provider.credential_paths and not auth.env_source(provider) and not any(
            _exists(HOME / path) for path in provider.credential_paths):
        return PENDING, 'No credential configured; authentication pending.'
    status = auth.probe(provider)
    state = DONE if status.state == auth.AUTHENTICATED else UNKNOWN if status.state in (
        auth.NOT_TESTED, auth.UNREACHABLE, auth.NA) else PENDING
    return state, status.state + ': ' + status.detail


import om_auth_registry as _auth
SETUP_PROBES = {p.setup_id: (lambda provider=p: _auth_setup(provider))
                for p in _auth.PROVIDERS if p.setup_id}
SETUP_PROBES.update({
    'orca-pairing': lambda: (OWNER, 'pairing lives on the clients'),
    'hermes-telegram': lambda: _telegram_token(),
    'hermes-recipient': _recipient,
    'preservation-deploy-key': _deploy_key,
    'browser-setup': lambda: _browser_profile(),
})


def readiness(role, found=None):
    """Installation completeness and setup readiness, kept apart: installed is not signed in.

    `found` is a missing_components answer, when the caller already has one."""
    import om_inventory
    try:
        if found is None:
            import om_machine_update
            found = om_machine_update.missing_components(pathlib.Path(INSTALLED), role)
        gaps = found['packages'] + found['tools'] + found['conflicts']
        installation = {'state': 'incomplete' if gaps else UNKNOWN if found['not_inspectable'] else 'complete',
                        'missing': gaps, 'not_inspectable': found['not_inspectable'],
                        'next': 'sudo omctl host update apply --missing' if gaps else ''}
    except Exception as e:
        installation = {'state': UNKNOWN, 'missing': [], 'not_inspectable': [type(e).__name__ + ': ' + str(e)[:160]], 'next': ''}
    setup = []
    for item in om_inventory.setup(role):
        try:
            state, evidence = SETUP_PROBES[item['id']]()
        except PermissionError:
            state, evidence = UNKNOWN, 'needs root here; run with sudo'
        except Exception as e:
            state, evidence = UNKNOWN, type(e).__name__ + ': ' + str(e)[:120]
        setup.append({'id': item['id'], 'title': item['title'], 'state': state, 'evidence': evidence,
                      'next': '' if state == DONE else item['how']})
    return {'installation': installation, 'setup': setup}


# ---------- the whole list ----------

def stages(role, seen=None):
    out = [vm(role), arch(role), lan(role), services(role), tailnet(role), workstation_key(role)]
    if role == 'dev':
        out.append(home_disk())
    out += [foundation(role, seen), access(role)]
    if role == 'dev':
        out += [logins(), repos(), worker_test(), *orca(), *hermes()]
    return out


def report(role):
    if role not in ROLES:
        raise ValueError('Rebuild status is available on dev only.')
    here = role_of_host()
    if here != role:
        rows = [stage('host', 'Run on ' + HOSTS[role], UNKNOWN,
                      'this is ' + (HOSTS.get(here) or 'not an OS machine') + '; each stage is read on the machine itself',
                      'ssh ' + HOSTS[role] + ' omctl host rebuild status', DOCS[role])]
        ready = None
    else:
        seen = {}
        rows = stages(role, seen)
        ready = readiness(role, seen or None)
    nxt = next((r for r in rows if r['state'] in (PENDING, UNKNOWN, OWNER) and r['next']), None)
    # Setup readiness is reported beside the stages; it never makes the rebuild incomplete.
    return {'role': role, 'host': HOSTS[role], 'stages': rows,
            'complete': not any(r['state'] in (PENDING, UNKNOWN) for r in rows),
            'next': nxt and {'id': nxt['id'], 'command': nxt['next']}, 'readiness': ready}


def render(d, st=None):
    from omctl.style import stdout
    st = st or stdout()
    kind = {DONE: 'ok', PENDING: 'warn', OWNER: 'info', UNKNOWN: 'refused', INFO: 'info'}
    lines = ['Rebuild status for ' + d['host'] + ' (see ' + DOCS[d['role']] + ')', '']
    for r in d['stages']:
        lines.append(st.status(kind[r['state']], f"{r['state']:<16}{r['title']}"))
        if r['evidence']:
            lines.append('      ' + r['evidence'])
        if r['next'] and r['state'] != DONE:
            lines.append('      next: ' + r['next'])
    ready = d.get('readiness')
    if ready:
        inst = ready['installation']
        lines += ['', 'Installation: ' + inst['state'] + (' (missing: ' + ', '.join(inst['missing'])[:160] + ')' if inst['missing'] else '')]
        if ready['setup']:
            lines += ['', 'Setup and sign-in (yours; not installation):']
            for r in ready['setup']:
                lines.append(st.status(kind[r['state']], f"{r['state']:<16}{r['title']}"))
                if r['next'] and r['state'] != DONE:
                    lines.append('      next: ' + r['next'])
    lines.append('')
    if d['complete']:
        lines.append(st.status('ok', 'Nothing is pending here; the owner-only steps above are yours to confirm.'))
    elif d['next']:
        lines.append(st.status('next', 'Next: ' + d['next']['command']))
    return '\n'.join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(prog='omctl host rebuild status', description=__doc__.split('\n\n')[0])
    ap.add_argument('action', choices=['status'])
    ap.add_argument('--role', choices=ROLES)
    ap.add_argument('--json', action='store_true')
    a = ap.parse_args(argv)
    role = a.role or role_of_host()
    if role is None:
        raise ValueError('This is not an OS machine; name one with --role dev.')
    d = report(role)
    print(json.dumps(d, indent=2) if a.json else render(d))
    return 0 if d['complete'] else 1
