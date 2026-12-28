"""`omctl host hermes ACTION`: status, chat, start, stop, restart, preserve and restore.

OM Hermes is one NousResearch Hermes Agent instance under its own account. This module
owns its lifecycle around om_hermes_update (program versions) and om_hermes_preserve
(published state). Native Hermes commands (auth, model, sessions, skills) are not
wrapped: `chat -- ARGS` runs the native CLI inside the same confinement. Telegram is the one
messaging transport: `telegram` stores its bot token root-only.

The CLI and the gateway share one HERMES_HOME. Hermes has no attach mode, so a chat takes
over from the gateway: the chat unit conflicts with om-hermes.service, and systemd starts
the gateway again when the chat ends, even if the SSH session drops.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys

import om_hermes_paths as hp
from om_core import DEV_HOST, INSTALLED, OWNER, atomic, boot_id, capture, iso_now, require_host, role_of_host, run
from omctl.style import echo

ACTIONS = ('status', 'chat', 'start', 'stop', 'restart', 'probe', 'telegram', 'preserve', 'restore', 'recover')
GUARD_REFUSED = 3
TEMPLATES = pathlib.Path(__file__).resolve().parents[1] / 'templates'


def reviewed_pin():
    """The Hermes pin of the installed release (the checkout's before the first install)."""
    import om_machine_update
    try:
        return hp.pin_of(om_machine_update.reviewed_pins(pathlib.Path(__file__).resolve().parents[1]))
    except (OSError, ValueError):
        return None


def registered() -> list[str]:
    from om_core import config
    try:
        return config()['repos']
    except (OSError, ValueError, KeyError):
        return []


# ---------- configuration Hermes enforces ----------

def managed_document(settings, admin=None, *, signed_in=None) -> str:
    if signed_in is None:
        signed_in = hp.signed_in_providers(hp.HERMES_HOME / 'auth.json')
    return hp.managed_text((TEMPLATES / 'hermes-managed.yaml').read_text(), settings, admin, signed_in=signed_in)


def managed_targets(ledger=None) -> dict[str, str]:
    """Read-only exact Hermes managed configuration targets matching write_managed()."""
    in_ledger = isinstance(ledger, dict) and (str(hp.MANAGED) in ledger or str(hp.MANAGED_ENV) in ledger)
    if not hp.SETTINGS.exists() and not in_ledger:
        return {}
    settings = hp.read_settings(registered())
    admin = hp.read_admin_state()
    return {
        str(hp.MANAGED): managed_document(settings, admin),
        str(hp.MANAGED_ENV): hp.managed_env_text(settings),
    }


def write_managed(settings, admin=None):
    """Root-owned /etc/hermes/config.yaml, readable by om-hermes only."""
    from om_manage import managed_write
    import pwd
    gid = pwd.getpwnam(hp.USER).pw_gid
    hp.MANAGED_DIR.mkdir(mode=0o750, exist_ok=True)
    os.chown(hp.MANAGED_DIR, 0, gid)
    os.chmod(hp.MANAGED_DIR, 0o750)
    changed = managed_write(hp.MANAGED, managed_document(settings, admin), 0o640)
    os.chown(hp.MANAGED, 0, gid)
    changed = managed_write(hp.MANAGED_ENV, hp.managed_env_text(settings), 0o640) or changed
    os.chown(hp.MANAGED_ENV, 0, gid)
    return changed


def ensure_settings(*, migrate=False):
    """The owner-edited settings file, created with safe defaults the first time."""
    if not hp.SETTINGS.exists():
        # Preferences stay out until the owner changes one: an earlier release then still reads the file.
        first = {k: v for k, v in hp.SETTINGS_DEFAULT.items() if k not in hp.PREFERENCES}
        atomic(hp.SETTINGS, json.dumps(first, indent=2) + '\n', 0o600)
    settings = hp.read_settings(registered())
    if migrate:
        stored = json.loads(hp.SETTINGS.read_text())
        if stored.get('busy_messages', 'queue') != 'queue':
            atomic(hp.SETTINGS, json.dumps(dict(stored, busy_messages='queue'), indent=2) + '\n', 0o600)
            echo('OM Hermes: retired busy_messages mode changed to queue; OS keeps covered inputs between turns.')
    return settings


def token_stored() -> bool:
    """Whether the Telegram bot token file exists; raises PermissionError without root (the folder
    is root-only), so an unreadable answer is never "absent"."""
    try:
        return os.stat(hp.TELEGRAM_ENV).st_size > 0
    except FileNotFoundError:
        return False


def store_token(token: str):
    """TELEGRAM_BOT_TOKEN=... in the root-only key folder, 0600, written atomically. The folder and
    the file are refused when they are a link or not the caller's, which is root: the action
    requires sudo."""
    import stat as st
    me = os.geteuid()
    try:
        info = hp.KEYS.lstat()
    except FileNotFoundError:
        hp.KEYS.mkdir(mode=0o700, parents=True)
        info = hp.KEYS.lstat()
    if not st.S_ISDIR(info.st_mode) or info.st_uid != me or info.st_mode & 0o077:
        raise ValueError(str(hp.KEYS) + ' must be a root-only folder (0700); it is not. Nothing was stored.')
    try:
        target = hp.TELEGRAM_ENV.lstat()
        if not st.S_ISREG(target.st_mode) or target.st_uid != me:
            raise ValueError(str(hp.TELEGRAM_ENV) + ' is not a root-owned file; inspect it. Nothing was stored.')
    except FileNotFoundError:
        pass
    atomic(hp.TELEGRAM_ENV, 'TELEGRAM_BOT_TOKEN=' + token + '\n', 0o600)


def telegram(do_apply) -> int:
    """Store the Telegram bot token from a hidden prompt. It is never printed, never in argv, and
    never in the Hermes home: systemd hands it to om-hermes.service alone (EnvironmentFile=).

    Once the administrator is set up (relay mode) the token belongs to the relay alone: this replaces
    it, after BotFather /revoke for example, and Hermes keeps its client token."""
    if (hp.read_admin_state() or {}).get('relay'):
        return telegram_rotate(do_apply)
    settings = ensure_settings() if do_apply else hp.read_settings(registered())
    echo('OM Hermes TELEGRAM ' + ('' if do_apply else 'PLAN'))
    echo('  Bot token            ' + ('stored (root-only, ' + str(hp.TELEGRAM_ENV) + ')' if token_stored() else 'not stored'))
    echo('  Enabled              ' + ('yes' if settings['telegram_enabled'] else
                                     'no: set telegram_enabled to true in ' + str(hp.SETTINGS)))
    echo('  Answered account     ' + ('telegram_user_id is set' if settings['telegram_user_id'] else
                                     'none yet: set telegram_user_id (digits) in ' + str(hp.SETTINGS)))
    if not do_apply:
        echo('\nNo changes made. Store or replace the token with: sudo omctl host hermes telegram apply')
        return 0
    import getpass
    token = getpass.getpass('Paste the bot token from @BotFather; it is not shown or stored anywhere else: ').strip()
    if not hp.TELEGRAM_TOKEN.fullmatch(token):
        raise ValueError('That is not a Telegram bot token (digits, a colon, then the secret); nothing was stored.')
    store_token(token)
    token = None
    echo('✓ Stored the bot token root-only in ' + str(hp.TELEGRAM_ENV) + '.')
    echo('Next: set telegram_enabled and telegram_user_id in ' + str(hp.SETTINGS)
         + ', then sudo omctl host hermes restart apply.')
    return 0


def telegram_rotate(do_apply) -> int:
    import om_admin_activate as act
    echo('OM Hermes TELEGRAM (relay mode)' + ('' if do_apply else ' PLAN'))
    echo('  Bot token            held by the relay alone (' + str(act.BOT_TOKEN) + '); Hermes holds a client token')
    if not do_apply:
        echo('\nWould: take the new token from a hidden prompt, store it for the relay only, restart the relay and '
             'check that Telegram accepts it. Same bot, same chat.')
        return 0
    import getpass
    token = getpass.getpass('Paste the new bot token from @BotFather; it is not shown or stored anywhere else: ').strip()
    if not hp.TELEGRAM_TOKEN.fullmatch(token):
        raise ValueError('That is not a Telegram bot token (digits, a colon, then the secret); nothing was stored.')
    try:
        out = act.rotate(token)
    except act.ActivationError as e:
        raise ValueError(str(e)) from None
    finally:
        token = None
    echo('✓ The relay holds the new token (custody ' + out['custody'] + ').')
    return 0


def seed(release, admin=None):
    """Seed the persona and workspace once and CE's skills while unedited, as om-hermes. Returns the
    result: seeded, upgraded and kept_edited file lists. Hermes code loads here (its default persona,
    its config editor), so the unit carries the gateway's protection."""
    import om_hermes_update as upd
    rc, out, err = upd.as_hermes([str(pathlib.Path(release) / 'venv/bin/python'), '-I', str(INSTALLED / 'bin/om-assist-state'),
                                  'seed', str(INSTALLED / 'templates/hermes-seed'), str(release)],
                                 props=hp.service_props(admin, guide=False) + ['PrivateNetwork=yes'],
                                 env=hp.service_env(admin=admin), timeout=120)
    if rc:
        raise ValueError('Seeding the Hermes home failed: ' + (out or err).strip()[-300:])
    return json.loads(out.strip().splitlines()[-1])


def prepare_protection(admin):
    """With env protection active, before a start: every mount point exists, created as om-hermes
    (never by root, never by systemd inside Hermes's home), and effective.env is rendered from the
    current user.env, so a start never runs on a stale or missing rendering."""
    import om_hermes_update as upd
    import om_hermes_state
    if not hp.env_protection(admin):
        return
    rc, out, err = upd.as_hermes(['/usr/bin/python3', '-I', str(INSTALLED / 'bin/om-assist-state'), 'protect-paths'],
                                 props=hp.service_props() + ['PrivateNetwork=yes'], timeout=60)
    if rc:
        raise ValueError('The protected mount points could not be created in the Hermes home: '
                         + (out or err).strip()[-300:])
    record = om_hermes_state.render_env(uid=upd.account()[0])
    if not record['ok']:
        echo('OM Hermes: ' + str(record.get('error')) + '; the last rendering of ' + str(hp.EFFECTIVE_ENV) + ' stays.')
    if record.get('refused'):
        echo('OM Hermes: user.env names settings only OS\'s administrator setup may set; not applied: '
             + ', '.join(r['name'] for r in record['refused'])[:300] + '.')


def prepare_start(*, settings=None):
    """Everything a start needs from root, before the gateway runs: settings, the managed
    configuration, the protected environment when active, and the seeded home."""
    import om_hermes_update as upd
    if upd.account() is None:
        raise ValueError('The om-hermes account is missing; sudo omctl host update apply creates it.')
    if settings is None:
        settings = ensure_settings(migrate=True)
    admin = hp.read_admin_state()
    write_managed(settings, admin)
    prepare_protection(admin)
    current = upd.installed()
    if current:
        for line in seed_report(seed(current['release'], admin)):
            echo(line)
    return settings


def seed_report(result) -> list[str]:
    """What seeding did, for the owner: what was seeded and which old jobs were retired."""
    lines = ['Seeded ' + name + '.' for name in result.get('seeded', [])]
    if (result.get('jobs') or {}).get('jobs'):
        lines.append('Scheduling is now yours to ask for: ' + str(result['jobs']['jobs']) + ' job(s) from before were '
                     'kept as data in ' + str(result['jobs']['folder']) + ' and will not run.')
    return lines


def guard_main() -> int:
    """ExecCondition=+ of om-hermes.service: refuse, with exit 3, anything a start must not run on."""
    import om_hermes_update as upd
    try:
        upd.startup_guard()
        if hp.HERMES_HOME.is_symlink() or (hp.HOME.exists() and hp.HOME.stat().st_uid != upd.account()[0]):
            raise ValueError(str(hp.HOME) + ' is not a directory owned by om-hermes.')
        st = hp.MANAGED.lstat()
        if hp.MANAGED.is_symlink() or st.st_uid != 0 or st.st_mode & 0o022:
            raise ValueError(str(hp.MANAGED) + ' must be a root-owned file om-hermes cannot write.')
        import yaml
        settings = hp.read_settings()
        admin = hp.read_admin_state()
        signed_in = hp.signed_in_providers(hp.HERMES_HOME / 'auth.json')
        errors = hp.managed_violations(yaml.safe_load(hp.MANAGED.read_text()) or {}, settings, admin,
                                       signed_in=signed_in)
        errors += admin_mode_violations(admin)
        st = hp.MANAGED_ENV.lstat()
        if hp.MANAGED_ENV.is_symlink() or st.st_uid != 0 or st.st_mode & 0o022:
            raise ValueError(str(hp.MANAGED_ENV) + ' must be a root-owned file om-hermes cannot write.')
        if hp.MANAGED_ENV.read_text() != hp.managed_env_text(settings):
            errors.append(str(hp.MANAGED_ENV) + ' must pin the Telegram home channel to the owner')
        if errors:
            raise ValueError('Managed Hermes configuration is not the reviewed one: ' + '; '.join(errors[:4])
                             + '. sudo omctl host hermes restart apply writes it from hermes.json.')
    except (OSError, ValueError, KeyError, TypeError) as e:
        print('om-hermes-guard: refused: ' + str(e), file=sys.stderr)
        return GUARD_REFUSED
    except Exception as e:  # a YAML parse error is a refusal too, never a start
        print('om-hermes-guard: refused: ' + type(e).__name__ + ': ' + str(e)[:200], file=sys.stderr)
        return GUARD_REFUSED
    print('om-hermes-guard: journal, release and managed configuration verified.')
    return 0


def admin_mode_violations(admin) -> list:
    """With an activation state, what this start would lack of it: the installed unit rendered from
    the state and loaded by systemd, and (env protection) the root-owned files it binds. Nothing
    before activation, so the 2.29.3 start is unchanged."""
    if not admin:
        return []
    errors = []
    template = (INSTALLED / 'templates/om-hermes.service').read_text()
    try:
        installed = hp.INSTALLED_UNIT.read_text()
    except FileNotFoundError:
        installed = ''
    if installed != hp.service_unit_text(template, admin):
        errors.append(str(hp.INSTALLED_UNIT) + ' is not rendered for the active admin mode (' + str(hp.ADMIN_STATE) + ')')
    else:
        rc, out = capture(['systemctl', 'show', hp.UNIT, '-p', 'NeedDaemonReload', '--value'], timeout=30)
        if rc or out.strip() != 'no':
            errors.append(hp.UNIT + ' changed on disk and is not loaded yet: systemctl daemon-reload')
    if hp.env_protection(admin):
        import stat as st
        for path in (hp.EFFECTIVE_ENV, hp.EMPTY_ENV, hp.INERT_JOBS):
            try:
                info = path.lstat()
                if not st.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                    errors.append(str(path) + ' must be a root-owned file nobody else can write')
            except FileNotFoundError:
                errors.append(str(path) + ' is missing')
    return errors


# ---------- the boundary record ----------

def fingerprint() -> dict:
    """Every input that decides what Hermes and its tasks may reach."""
    lib, templates = INSTALLED / 'lib', INSTALLED / 'templates'
    paths = {'om_hermes_broker.py': lib / 'om_hermes_broker.py', 'om_hermes_paths.py': lib / 'om_hermes_paths.py',
             'om_hermes.py': lib / 'om_hermes.py',
             'om-hermes-probe': INSTALLED / 'bin/om-hermes-probe', 'om_polkit.py': lib / 'om_polkit.py',
             'om_policy.py': lib / 'om_policy.py',
             'om_owner_pts.py': lib / 'om_owner_pts.py', 'om-owner-pts': INSTALLED / 'bin/om-owner-pts',
             'om-hermes.service': templates / 'om-hermes.service',
             'om-hermes-boundary.service': templates / 'om-hermes-boundary.service',
             'om-hermes-boundary': INSTALLED / 'bin/om-hermes-boundary',
             'om-hermes-broker@.service': templates / 'om-hermes-broker@.service', 'hermes.json': hp.SETTINGS}
    if os.path.lexists(hp.ADMIN_STATE):
        paths['admin-mode.json'] = hp.ADMIN_STATE      # activating or changing the mode needs a new probe
    import om_settings as _settings
    out = {}
    for key, path in paths.items():
        try:
            raw = path.read_bytes()
            if key == 'om-hermes-broker@.service':
                raw = _settings.render_unit_template(raw.decode('utf-8')).encode('utf-8')
            out[key] = hashlib.sha256(raw).hexdigest()
        except (OSError, UnicodeDecodeError, ValueError):
            out[key] = None
    return out


EXPECTED_PROBES = {'service': ('unprivileged', 'no_new_privileges', 'owner_home_hidden', 'managed_config_readonly',
                               'hermes_home_writable', 'system_bus_hidden'),
                   'task': ('unprivileged', 'no_new_privileges', 'owner_credentials_hidden', 'other_projects_hidden',
                            'canonical_git_readonly', 'worktree_pointer_readonly', 'worktree_writable', 'no_network',
                            'system_bus_hidden'),
                   'observe': ('unprivileged', 'no_new_privileges', 'manage_units_denied')}


def probe() -> dict:
    """Run the boundary probe in each confinement and record a root-owned verdict."""
    import om_hermes_update as upd
    import shutil
    import tempfile
    probe_bin = str(INSTALLED / 'bin/om-hermes-probe')
    results = {}
    admin = hp.read_admin_state()
    rc, out, err = upd.as_hermes(['/usr/bin/python3', '-I', probe_bin, 'service'], props=hp.service_props(admin),
                                 env=hp.service_env(admin=admin), timeout=60)
    results['service'] = _parse_probe(out)
    base = pathlib.Path(tempfile.mkdtemp(prefix='om-hermes-probe-', dir='/run'))
    try:
        canon, wt, scratch = base / 'canon', base / 'wt', base / 'scratch'
        for d in (canon / '.git', wt, scratch):
            d.mkdir(parents=True)
        (wt / '.git').write_text('gitdir: ' + str(canon / '.git/worktrees/wt') + '\n')
        from om_core import uidgid
        for p in (base, canon, canon / '.git', wt, wt / '.git', scratch):
            os.chown(p, *uidgid())
        os.chmod(base, 0o755)
        _, args = upd.unit_argv('probe', OWNER, hp.task_props(canon, wt, scratch), hp.task_env(scratch),
                                ['/usr/bin/python3', '-I', probe_bin, 'task', str(canon), str(wt)])
        p = run(args, check=False, timeout=60, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        results['task'] = _parse_probe(p.stdout)
    finally:
        shutil.rmtree(base, ignore_errors=True)
    from om_hermes_broker import ROOT_PATH, observe_props
    _, args = upd.unit_argv('probe', OWNER, observe_props(bus=True), {'HOME': '/tmp', 'PATH': ROOT_PATH},
                            ['/usr/bin/python3', '-I', probe_bin, 'observe'])
    p = run(args, check=False, timeout=60, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    results['observe'] = _parse_probe(p.stdout)
    passed = all(results[k].get(c) is True for k, checks in EXPECTED_PROBES.items() for c in checks)
    record = {'schema_version': 1, 'generated_at': iso_now().isoformat(), 'boot_id': boot_id(), 'passed': passed,
              'checks': results, 'fingerprint': fingerprint()}
    hp.STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic(hp.BOUNDARY, json.dumps(record, indent=2) + '\n', 0o644)
    return record


def _parse_probe(out) -> dict:
    try:
        return json.loads((out or '').strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {'error': 'probe output was not JSON'}


def renew_boundary(*, force=False):
    from om_core import lock
    with lock('/run/om-hermes-boundary-probe.lock', timeout=180):
        if not force and boundary_state()[0] == 'PASS':
            return json.loads(hp.BOUNDARY.read_text())
        return probe()


def boundary_state() -> tuple[str, str]:
    """(PASS | FAIL | NOT_TESTED, detail) for the recorded boundary probe."""
    try:
        st = hp.BOUNDARY.lstat()
        if hp.BOUNDARY.is_symlink() or st.st_uid != 0 or st.st_mode & 0o022:
            return 'NOT_TESTED', 'boundary record is not a root-owned file'
        d = json.loads(hp.BOUNDARY.read_text())
    except FileNotFoundError:
        return 'NOT_TESTED', 'no boundary probe recorded; startup certifies it, or run sudo omctl host hermes probe apply'
    except PermissionError:
        return 'NOT_TESTED', 'the boundary record needs root to read: sudo omctl host check'
    except (OSError, ValueError) as e:
        return 'NOT_TESTED', 'boundary record not readable: ' + type(e).__name__
    if d.get('boot_id') != boot_id():
        return 'NOT_TESTED', 'boundary probe belongs to another boot'
    if d.get('fingerprint') != fingerprint():
        return 'NOT_TESTED', 'broker, policy, unit or settings changed after the last probe'
    if not d.get('passed'):
        failed = [k + '.' + c for k, checks in EXPECTED_PROBES.items() for c in checks
                  if d.get('checks', {}).get(k, {}).get(c) is not True]
        return 'FAIL', 'boundary probe failed: ' + ', '.join(failed[:6])
    from om_core import local_time
    return 'PASS', 'boundary probe passed at ' + local_time(d.get('generated_at'))


# ---------- status ----------

def status_model(*, monitor=False) -> dict:
    import om_hermes_update as upd
    pin = reviewed_pin()
    m = {'schema': 1, 'program': upd.summary(pin), 'pin_display': hp.display(pin) if pin else None,
         'account': upd.account() is not None}
    level, text = boundary_state()
    m['boundary'] = {'status': level, 'detail': text}
    try:
        status_settings = hp.read_settings(registered())
    except (OSError, ValueError):
        status_settings = None
    from om_orca_names import route_label
    eff_model = (status_settings or hp.SETTINGS_DEFAULT).get('model_id') or hp.SETTINGS_DEFAULT['model_id']
    eff_effort = (status_settings or hp.SETTINGS_DEFAULT).get('effort') or hp.SETTINGS_DEFAULT['effort']
    m['model'] = {
        'model_id': eff_model,
        'effort': eff_effort,
        'label': route_label(eff_model, eff_effort),
        'fallback': [
            {'provider': r['provider'], 'model': r['model'], 'effort': r['effort'],
             'label': route_label(r['model'], r['effort'])}
            for r in hp.FALLBACK_ROUTES
        ],
    }
    try:
        import yaml
        doc = yaml.safe_load(hp.MANAGED.read_text()) or {}
        settings = status_settings
        if os.access(hp.HOME, os.X_OK):
            signed_in = hp.signed_in_providers(hp.HERMES_HOME / 'auth.json')
            errors = hp.managed_violations(doc, settings, hp.read_admin_state(), signed_in=signed_in)
        else:
            errors = hp.managed_violations(doc, settings, hp.read_admin_state(), auth_unreadable=True)
        if settings is not None and (not hp.MANAGED_ENV.is_file()
                                     or hp.MANAGED_ENV.read_text() != hp.managed_env_text(settings)):
            errors.append(str(hp.MANAGED_ENV) + ' must pin the Telegram home channel to the owner')
        m['managed'] = {'status': 'DRIFT' if errors else 'PASS', 'detail': errors[:5]}
    except FileNotFoundError:
        m['managed'] = {'status': 'MISSING', 'detail': 'written by sudo omctl host hermes start apply'}
    except PermissionError:
        m['managed'] = {'status': 'NOT_TESTED', 'detail': 'the managed configuration needs root to read: sudo omctl host check'}
    except Exception as e:
        m['managed'] = {'status': 'NOT_TESTED', 'detail': type(e).__name__}
    home = hp.HERMES_HOME
    try:
        # /home/om-hermes is 0700: without sudo every probe below would read as "absent".
        if not os.access(hp.HOME, os.X_OK):
            raise PermissionError('run with sudo to inspect personal state')
        if not monitor:
            signed_in = hp.signed_in_providers(home / 'auth.json')
            m['auth'] = {'codex_login_present': (home / 'auth.json').is_file(),
                         'telegram_token_stored': token_stored(),
                         'signed_in_providers': sorted(signed_in),
                         'fallback_providers': hp.effective_fallback_providers(signed_in)}
        jobs = home / 'cron/jobs.json'
        count = 0
        if jobs.is_file() and not jobs.is_symlink() and jobs.stat().st_size < 4 * 1024**2:
            data = json.loads(jobs.read_text() or '{}')
            rows = data.get('jobs', data) if isinstance(data, dict) else data
            count = len(rows) if isinstance(rows, (list, dict)) else 0
        m['cron'] = {'jobs': count}
        if not monitor:
            rc, out = capture(['du', '-sb', str(home)], timeout=60)
            m['storage'] = {'hermes_home_bytes': int(out.split()[0]) if rc == 0 and out else None}
    except (OSError, ValueError) as e:
        m['auth'] = m['cron'] = m['storage'] = {'detail': 'not inspectable without sudo: ' + type(e).__name__}
    m['listeners'] = listeners()
    if monitor:
        return m
    try:
        m['telegram'] = telegram_adapter(hp.read_settings(registered()))
    except (OSError, ValueError) as e:
        m['telegram'] = {'status': 'NOT_TESTED', 'detail': 'settings not readable: ' + type(e).__name__}
    try:
        s = hp.read_settings(registered())
        m['settings'] = {'model_id': s['model_id'] or 'chosen natively (hermes model)', 'effort': s['effort'] or 'native default',
                         'telegram_enabled': s['telegram_enabled'], 'telegram_user_id_set': bool(s['telegram_user_id']),
                         'state_repo': s['state_repo'], 'age_recipient_set': bool(s['age_recipient']),
                         'lfs_cap_bytes': s['lfs_cap_bytes']}
    except (OSError, ValueError) as e:
        m['settings'] = {'detail': 'not readable: ' + str(e)[:160]}
    return m


TELEGRAM_DIST = 'python_telegram_bot-'


def telegram_adapter(settings) -> dict:
    """Whether Hermes can create its Telegram adapter, when Telegram is on: a running gateway with a
    good configuration is not enough (2.29.0 shipped a release without python-telegram-bot, and
    lazy installs are off). Anyone can read that the installed release carries the package; as
    root, Hermes's own requirement check and the adapter object are proven too, as om-hermes behind
    the home checks."""
    import om_hermes_update as upd
    if not settings.get('telegram_enabled'):
        return {'status': 'OFF', 'detail': 'Telegram is off in ' + str(hp.SETTINGS)}
    try:
        current = upd.installed()
    except (OSError, ValueError) as e:
        return {'status': 'NOT_TESTED', 'detail': 'the installed release does not verify: ' + type(e).__name__}
    if current is None:
        return {'status': 'FAIL', 'detail': 'no Hermes release is installed'}
    release = pathlib.Path(current['release'])
    dists = sorted(release.glob('venv/lib/python*/site-packages/' + TELEGRAM_DIST + '*.dist-info'))
    if not dists:
        return {'status': 'FAIL', 'detail': 'the installed Hermes release lacks python-telegram-bot, so the Telegram '
                'adapter cannot be created: sudo omctl host update apply rebuilds it, then sudo omctl host '
                'hermes restart apply'}
    version = dists[-1].name[len(TELEGRAM_DIST):-len('.dist-info')]
    if os.geteuid() != 0:
        return {'status': 'PASS', 'detail': 'python-telegram-bot ' + version + ' in the installed release (with sudo, '
                'the adapter itself is built too)'}
    try:
        admin = hp.read_admin_state()
    except (OSError, ValueError) as e:
        return {'status': 'NOT_TESTED', 'detail': 'the admin-mode state is unreadable: ' + type(e).__name__}
    rc, out, err = upd.as_hermes(hp.guarded(release, [release / 'venv/bin/python', '-I',
                                                      INSTALLED / 'bin/om-assist-state', 'telegram-ready']),
                                 props=hp.service_props(admin), env=hp.service_env(admin=admin),
                                 timeout=120, extra=['PrivateNetwork=yes'])
    try:
        result = json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        result = {'ready': False, 'detail': (err or out).strip()[-240:] or 'no answer'}
    return {'status': 'PASS' if rc == 0 and result.get('ready') else 'FAIL', 'detail': str(result.get('detail'))}


def guide_line() -> str:
    """The line CE's installed guide ends with (om_hermes_paths.guide_line); a stored prompt without it
    predates the guide."""
    return hp.guide_line()


def refresh_sessions(release, admin=None) -> dict:
    """At an activation, with the gateway stopped: sessions holding an older guide rebuild on their next turn.
    A failure is reported, never fatal: every CE result also names the current guide."""
    import om_hermes_update as upd
    release = pathlib.Path(release)
    rc, out, err = upd.as_hermes(hp.guarded(release, [release / 'venv/bin/python', '-I',
                                                      INSTALLED / 'bin/om-assist-state', 'refresh-sessions', guide_line()]),
                                 props=hp.service_props(admin), env=hp.service_env(release, admin), timeout=120,
                                 extra=['PrivateNetwork=yes'])
    try:
        result = json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        result = {'error': (err or out).strip()[-200:] or 'no answer'}
    if rc or 'error' in result:
        echo('OM Hermes: chats keep their earlier guide until their next compaction (' + str(result.get('error'))[:200]
             + '); OS\'s results name the current one.')
    elif result.get('reset'):
        echo('OM Hermes: ' + str(result['reset']) + ' chat(s) pick up this release\'s guide on their next message.')
    return result


# Linux reserves these initial namespace inodes in include/uapi/linux/nsfs.h.
HOST_SOCKET_NAMESPACES = {'pid': 0xEFFFFFFC, 'net': 0xEFFFFFF9, 'cgroup': 0xEFFFFFFB, 'user': 0xEFFFFFFD}


def _host_socket_view() -> bool:
    try:
        return all(os.readlink('/proc/self/ns/' + kind) == f'{kind}:[{inode}]'
                   for kind, inode in HOST_SOCKET_NAMESPACES.items())
    except OSError:
        return False


def _socket_rows(out: str):
    for line in out.splitlines():
        fields = line.split(maxsplit=6)
        if fields and not (fields[0] == 'tcp' and len(fields) >= 2 and fields[1] != 'LISTEN'):
            yield line, fields


def _socket_metadata(fields: list[str]) -> tuple[dict[str, str], str]:
    if len(fields) != 7:
        return {}, ''
    # iproute2 prints UID, inode and cookie before the raw cgroup path.
    prefix, _, cgroup = fields[6].partition(' cgroup:')
    metadata = {}
    for word in prefix.split():
        key, sep, value = word.partition(':')
        if sep and key in ('uid', 'ino', 'sk'):
            metadata[key] = value if key not in metadata else ''
    return metadata, cgroup


def _socket_key(fields: list[str], metadata: dict[str, str]) -> tuple[str, ...] | None:
    inode, cookie = metadata.get('ino', ''), metadata.get('sk', '')
    if (len(fields) == 7 and re.fullmatch(r'[1-9][0-9]{0,9}', inode)
            and re.fullmatch(r'[0-9a-f]{1,16}', cookie) and int(cookie, 16)):
        return (*fields[:2], *fields[4:6], inode, cookie)
    return None


def listeners() -> dict:
    """Check Hermes TCP listeners and UDP sockets from the host's socket view."""
    import om_hermes_update as upd
    if not _host_socket_view():
        return {'status': 'NOT_TESTED', 'rows': [], 'unexpected': [],
                'detail': 'The listener check requires the host namespaces.'}
    ids = upd.account()
    if ids is None:
        return {'status': 'N/A', 'rows': []}
    command = ['ss', '-H', '-anute', '--cgroup']
    rc, out = capture(command)
    if rc:
        return {'status': 'NOT_TESTED', 'rows': [], 'unexpected': [], 'detail': 'The socket scan failed.'}
    uid, gateway_group = str(ids[0]), hp.CGROUP_PREFIX + hp.UNIT
    rows, candidate, incomplete = [], None, False
    for line, fields in _socket_rows(out):
        if len(fields) != 7 or fields[0] not in ('tcp', 'udp'):
            incomplete = True
            continue
        metadata, path = _socket_metadata(fields)
        # Text can identify rows to reject. Exact membership is proven by the kernel filter below.
        path_parts = path.split(maxsplit=1)
        cgroup = path_parts[0] if path_parts else ''
        socket_uid = metadata.get('uid', '0')
        if not cgroup.startswith('/') or not socket_uid.isdigit():
            incomplete = True
        if socket_uid != uid and cgroup != gateway_group and not cgroup.startswith(gateway_group + '/'):
            continue
        rows.append(line)
        if fields[:2] == ['tcp', 'LISTEN'] and cgroup == gateway_group:
            address = re.fullmatch(r'127\.0\.0\.1:([0-9]{1,5})', fields[4])
            if address and 0 < int(address[1]) <= 65535:
                candidate = _socket_key(fields, metadata)
    one_gateway_socket = False
    if len(rows) == 1 and candidate is not None and role_of_host() == 'dev':
        rc, group_out = capture([*command, 'cgroup', '=', gateway_group])
        group_rows = list(_socket_rows(group_out))
        if rc == 0 and len(group_rows) == 1:
            _, fields = group_rows[0]
            metadata, _ = _socket_metadata(fields)
            one_gateway_socket = _socket_key(fields, metadata) == candidate
    unexpected = [] if one_gateway_socket else rows[:8]
    return {'status': 'FAIL' if unexpected else 'NOT_TESTED' if incomplete else 'PASS',
            'rows': rows[:8], 'allowed': rows if one_gateway_socket and not incomplete else [],
            'unexpected': unexpected}


def render_status(m) -> str:
    p = m['program']
    lines = ['OM Hermes STATUS', '',
             '  Pin (reviewed)       ' + str(m.get('pin_display') or 'none in this release'),
             '  Installed            ' + str(p.get('installed') or 'none'),
             '  Mode                 ' + mode_line(p.get('lifecycle')),
             '  Running              ' + (str(p.get('running') or '-') + '  (gateway ' + str(p.get('service')) + ', '
                                         + str(p.get('enabled') or 'unknown') + ')'),
             '  Staged               ' + str(p.get('staged') or 'none'),
             '  Action               ' + ('ACTIVATION PENDING: sudo omctl host hermes restart apply' if p.get('pending')
                                         else 'none'),
             '  Boundary             ' + m['boundary']['status'] + ' — ' + m['boundary']['detail'],
             '  Managed config       ' + m['managed']['status'] + ('' if not m['managed'].get('detail') else
                                                                  ' — ' + str(m['managed']['detail'])),
             '  Listeners            ' + m['listeners']['status'],
             '  Telegram adapter     ' + m['telegram']['status'] + ' — ' + str(m['telegram']['detail'])]
    model_info = m.get('model')
    if isinstance(model_info, dict) and model_info.get('label'):
        fb_labels = [f['label'] for f in (model_info.get('fallback') or []) if isinstance(f, dict) and f.get('label')]
        model_line = str(model_info['label'])
        if fb_labels:
            model_line += ' → ' + ' → '.join(fb_labels) + ' (fallback when signed in)'
        lines.append('  Model                ' + model_line)
    auth = m.get('auth', {})
    if 'codex_login_present' in auth:
        fallbacks = auth.get('fallback_providers') or []
        lines += ['  Codex login          ' + ('present' if auth['codex_login_present'] else
                                              'absent: omctl host hermes chat -- auth add openai-codex'),
                  *(['  Fallback providers   ' + ', '.join(f"{f['provider']}/{f['model']}" for f in fallbacks)]
                    if fallbacks else []),
                  '  Telegram token       ' + ('stored' if auth['telegram_token_stored'] else
                                              'not stored: sudo omctl host hermes telegram apply'),
                  '  Scheduled jobs       ' + str(m['cron']['jobs']) + ' (the ones you asked for; OS installs none)',
                  '  History on disk      ' + (str(m['storage']['hermes_home_bytes'] // 1024**2) + ' MiB'
                                             if m['storage'].get('hermes_home_bytes') is not None else 'unknown')]
    else:
        lines.append('  Personal state       ' + str(auth.get('detail')))
    if p.get('detail'):
        lines += ['', '  ' + p['detail']]
    return '\n'.join(lines)


def mode_line(life) -> str:
    if not life:
        return 'unknown'
    return life['mode'] + (' (' + life['level'] + ')' if life['level'] not in ('PASS', 'INFO') else '') + ' — ' + life['detail']


def status_exit(m) -> int:
    p = m['program']
    bad = (p.get('pending') or m['boundary']['status'] == 'FAIL' or m['managed']['status'] == 'DRIFT'
           or m['listeners']['status'] == 'FAIL' or m['telegram']['status'] == 'FAIL'
           or (p.get('lifecycle') or {}).get('level') in ('FAIL', 'WARN'))
    return 1 if bad else 0


def doctor_rows(*, monitor=False) -> list[dict]:
    """The Hermes rows of `omctl host check`; a machine without Hermes gets one INFO row."""
    import om_hermes_update as upd
    if upd.account() is None:
        return [{'level': 'INFO', 'check': 'hermes', 'detail': 'OM Hermes is not installed on this machine.'}]
    m = status_model(monitor=True) if monitor else status_model()
    p = m['program']
    rows = []
    def add(level, check, text):
        rows.append({'level': level, 'check': 'hermes-' + check, 'detail': text})
    life = p.get('lifecycle') or {'mode': 'unknown', 'level': 'NOT_TESTED', 'detail': str(p.get('detail'))}
    # The gateway is paused on purpose while a chat owns the home: the mode decides, not the gateway alone.
    running = life['mode'] in ('gateway', 'interactive', 'conflict')
    add(life['level'], 'service', life['mode'] + ': ' + life['detail'])
    add('WARN' if p.get('pending') else 'PASS', 'release',
        'installed ' + str(p.get('installed')) + ', running ' + str(p.get('running')) +
        (', staged ' + str(p['staged']) if p.get('staged') else '') +
        ('; ACTIVATION PENDING' if p.get('pending') else ''))
    level = m['boundary']['status']
    add(level if level != 'NOT_TESTED' or running else 'INFO', 'boundary', m['boundary']['detail'])
    add({'PASS': 'PASS', 'DRIFT': 'FAIL', 'MISSING': 'INFO'}.get(m['managed']['status'], 'NOT_TESTED'),
        'managed-config', str(m['managed'].get('detail') or 'root-owned, reviewed keys hold'))
    sockets = m['listeners']
    if sockets['status'] == 'PASS':
        detail = 'one Hermes service loopback TCP listener' if sockets.get('allowed') else 'none: Telegram polls'
    else:
        detail = sockets.get('detail') or str(sockets.get('unexpected'))
    add(sockets['status'] if sockets['status'] != 'N/A' else 'INFO', 'listeners', detail)
    if not monitor:
        add({'OFF': 'INFO'}.get(m['telegram']['status'], m['telegram']['status']), 'telegram', str(m['telegram']['detail']))
    jobs = (m.get('cron') or {}).get('jobs')
    if jobs is not None:
        add('INFO', 'scheduled-jobs', str(jobs) + ' scheduled jobs (the ones you asked for; OS installs none)')
    if monitor:
        return rows
    rc, out = capture(['systemctl', 'show', hp.SLICE, '-p', 'MemoryCurrent', '-p', 'MemoryMax', '-p', 'TasksCurrent'])
    rows.append({'level': 'INFO', 'check': 'hermes-resources', 'detail': out})
    return rows


# ---------- lifecycle ----------

def start(do_apply) -> int:
    import om_hermes_update as upd
    if not do_apply:
        echo('Would: write /etc/hermes/config.yaml from /etc/om/hermes.json, seed the Hermes home '
             'once, enable the broker socket and om-hermes.service, start and verify it, then record the '
             'boundary probe. Orca is not touched.')
        return 0
    with upd.management():
        # activate() prepares the start itself: settings, managed file, seed.
        run(['systemctl', 'enable', '--now', hp.BROKER_SOCKET])
        run(['systemctl', 'enable', hp.UNIT])
        result = upd.activate(reason='start')
    record = renew_boundary()
    echo('✓ OM Hermes ' + result['action'] + (': ' + result['identity'] if result.get('identity') else '') + '.')
    echo(('✓' if record['passed'] else '✕') + ' Boundary probe ' + ('passed' if record['passed'] else 'FAILED')
         + '; recorded in ' + str(hp.BOUNDARY))
    echo('Next, in an owner shell: omctl host hermes chat -- auth add openai-codex (sign in), then '
         'omctl host hermes chat. Telegram: sudo omctl host hermes telegram (docs/agents/HERMES.md).')
    return 0 if record['passed'] else 1


def stop(do_apply) -> int:
    import om_hermes_update as upd
    if not do_apply:
        echo('Would: stop and disable om-hermes.service and the broker socket. Personal state, releases and '
             'Orca are untouched; OS, Pod and Orca keep working without Hermes.')
        return 0
    with upd.management():
        live = upd.chats()
        if live:
            raise ValueError('A Hermes chat is open (' + ', '.join(live) + '); systemd would start the gateway again '
                             'when it ends. End the chat, then stop Hermes.')
        run(['systemctl', 'disable', '--now', hp.UNIT], check=False)
        run(['systemctl', 'disable', '--now', hp.BROKER_SOCKET], check=False)
    echo('✓ OM Hermes stopped and disabled. Start it again with sudo omctl host hermes start apply.')
    return 0


def restart(do_apply) -> int:
    import om_hermes_update as upd
    s = upd.summary(reviewed_pin())
    if not do_apply:
        echo('Would: ' + ('recover the interrupted activation; ' if s.get('detail') else '')
             + ('activate staged release ' + str(s['staged']) if s.get('staged') else 'restart ' + str(s.get('installed')))
             + ' with a Hermes-only transaction (runtime rollback on failure), then record the boundary probe. '
             'Orca is not touched.')
        return 0
    with upd.management():
        binding = os.environ.pop(upd.CONFIGURE_RESTART_ENV, None)
        if binding is None:
            result = upd.activate(reason='restart')
        else:
            configure = json.loads(binding)
            if configure is None:
                raise ValueError('Invalid Hermes configure restart binding.')
            result = upd.activate(configure=configure)
    record = renew_boundary()
    echo('✓ OM Hermes ' + result['action'] + (': ' + result['identity'] if result.get('identity') else '') + '.')
    echo(('✓' if record['passed'] else '✕') + ' Boundary probe ' + ('passed.' if record['passed'] else 'FAILED.'))
    return 0 if record['passed'] else 1


# ---------- chat ----------

SETTLE_SECONDS = 120
SETTLED = ('active', 'inactive', 'failed')


def settle(timeout=SETTLE_SECONDS) -> str:
    """Wait until om-hermes.service is settled: no queued job, and active, inactive or failed.

    A chat's end queues the gateway start (OnSuccess=/OnFailure=). A chat that conflicts with
    the gateway while a job is queued is a destructive systemd transaction, and a gateway
    caught starting, stopping or waiting to restart after a crash would be misread; so every
    chat waits for a settled state before it starts and after it ends."""
    import time
    deadline = time.monotonic() + timeout
    said = False
    while True:
        rc, out = capture(['systemctl', 'show', hp.UNIT, '-p', 'Job', '-p', 'ActiveState'])
        props = dict(line.split('=', 1) for line in out.splitlines() if '=' in line)
        if rc != 0 or 'ActiveState' not in props:
            raise ValueError('Cannot read the state of ' + hp.UNIT + ': ' + out.strip()[:200])
        if not props.get('Job') and props['ActiveState'] in SETTLED:
            return props['ActiveState']
        if time.monotonic() >= deadline:
            raise ValueError(hp.UNIT + ' did not settle within ' + str(timeout) + ' s (' + props['ActiveState']
                             + (', job queued' if props.get('Job') else '') + '); see sudo omctl host hermes status. '
                             'If it keeps restarting, stop it with sudo omctl host hermes stop apply, then chat.')
        if not said:
            echo('OM Hermes: waiting for the gateway to settle (' + props['ActiveState'] + ') ...')
            said = True
        time.sleep(0.5)

def chat(project, task, native) -> int:
    """The confined Hermes CLI in the owner's terminal, taking over from the gateway."""
    import om_hermes_update as upd
    from om_core import require_owner
    from om_context import inspect
    require_host(DEV_HOST, root=False)
    require_owner('omctl host hermes chat')
    if inspect(os.getpid()).get('no_new_privileges') != 0:
        raise ValueError('Run omctl host hermes chat from an SSH owner shell; this context cannot use sudo.')
    if not hp.CURRENT.is_symlink():
        raise ValueError('No Hermes release is installed; run sudo omctl host update apply, then '
                         'sudo omctl host hermes start apply.')
    # The gateway's own protection, from the unit it runs (the owner cannot read the root-only state):
    # one process owns the home at a time, and each gets the same mounts.
    admin = hp.installed_admin_state()
    extra, env = [], hp.service_env(admin=admin)
    if bool(project) != bool(task):
        raise ValueError('--project and --task go together: they name the one worktree this chat may edit.')
    if project:
        from om_core import REPO, SLUG, name
        name(project, REPO)
        name(task, SLUG)
        if project not in registered():
            raise ValueError('Project not registered: ' + project + '. See omctl projects list.')
        env['OM_HERMES_SCOPE'] = project + '/' + task
    open_chats = upd.chats()
    if open_chats:
        raise ValueError('A Hermes chat is already open (' + ', '.join(open_chats) + '); one process owns the '
                         'Hermes home at a time. End it first.')
    # The owner comes first: a monitor investigation gives way. Its hand-back (OnSuccess=/OnFailure=)
    # queues the gateway, which settle() waits for and this chat's Conflicts= then pauses again.
    for unit in upd.investigations():
        capture(['sudo', '-n', 'systemctl', 'stop', unit], timeout=40)
    was_running = settle() == 'active'
    # Conflicts= alone does not order anything: After= makes systemd finish stopping the
    # gateway before the chat starts, so the two never run on the home together.
    extra += ['Conflicts=' + hp.UNIT, 'After=' + hp.UNIT, 'ExecStartPre=' + hp.EFFECTIVE_CHECK]
    if was_running:
        extra += ['OnSuccess=' + hp.UNIT, 'OnFailure=' + hp.UNIT]
        echo('OM Hermes: the Telegram gateway pauses while this chat is open and is back before this '
             'command returns (Hermes has no attach mode, so one process owns the home at a time). '
             'Messages sent meanwhile wait on Telegram.')
    if project:
        echo('Scope: ' + project + '/' + task + ' (edits only in ~/worktrees/' + project + '/' + task
             + ' on hermes/' + task + ').')
    for key in ('TERM', 'COLORTERM'):
        if os.environ.get(key):
            env[key] = os.environ[key]
    upd.ensure_guide_target(sudo=True, runner=run)     # never a root-owned ~/.hermes from the guide's mount
    unit, args = upd.unit_argv('chat', hp.USER, hp.service_props(admin), env,
                               [str(hp.CURRENT / 'venv/bin/hermes'), *(native or ['chat'])], pty=True,
                               extra=['Slice=' + hp.SLICE, 'WorkingDirectory=' + str(hp.WORKSPACE)] + extra)
    try:
        result = run(['sudo', '-n', *args], check=False, timeout=None)
    except KeyboardInterrupt:
        capture(['sudo', '-n', 'systemctl', 'stop', unit + '.service'], timeout=40)
        if was_running:
            # Stopping a chat that was still waiting cancels its start, and with it the
            # OnSuccess=/OnFailure= hand-back: queue the gateway's return for the abandoned chat.
            capture(['sudo', '-n', 'systemctl', 'start', '--no-block', hp.UNIT], timeout=40)
        raise
    finally:
        if was_running:
            back = hand_back(unit)
        collect(unit)
    if was_running and not back:
        return result.returncode or 1
    return result.returncode


def chat_gone(unit, timeout=SETTLE_SECONDS) -> bool:
    """Wait until the chat unit has ended, so the gateway is judged after its hand-back fired.
    systemd-run can return early (a detach, a signal) while the unit still waits or runs."""
    import time
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rc, out = capture(['systemctl', 'show', unit + '.service', '-p', 'ActiveState', '-p', 'Job', '-p', 'LoadState'])
        props = dict(line.split('=', 1) for line in out.splitlines() if '=' in line)
        if rc == 0 and not props.get('Job') and (props.get('LoadState') == 'not-found'
                                                 or props.get('ActiveState') in ('inactive', 'failed')):
            return True
        time.sleep(0.5)
    return False


def hand_back(unit) -> bool:
    """Wait for the gateway start the chat's end queued, and report it.

    OnSuccess=/OnFailure= queue that start, which also brings the gateway back after a
    dropped SSH session. Nothing here starts it: an owner's deliberate stop from another
    shell is never undone. Waiting is what keeps the next chat from racing it."""
    if not chat_gone(unit):
        echo('OM Hermes: the chat unit ' + unit + '.service is still running; the gateway comes back '
             'when it ends.')
        return False
    try:
        state = settle()
    except ValueError as e:
        echo('OM Hermes: ' + str(e))
        return False
    if state != 'active':
        echo('OM Hermes: the gateway did not come back (' + state + '); its start checks may have refused it. '
             'Run sudo omctl host hermes restart apply, which says why.')
        return False
    return True


def collect(unit) -> None:
    """Clear this chat's own unit when it ended failed; its exit status was returned here.

    --collect cannot remove a unit while the gateway start its end queued is still pending,
    and systemd does not try again, so every failed chat stayed in failed-units for good.
    Only this unit, only once it has ended; its log stays in the journal. A chat whose SSH
    session dropped never gets here, and stays failed until the owner looks."""
    rc, out = capture(['systemctl', 'show', unit + '.service', '-p', 'ActiveState', '-p', 'Job'])
    props = dict(line.split('=', 1) for line in out.splitlines() if '=' in line)
    if rc == 0 and props.get('ActiveState') == 'failed' and not props.get('Job'):
        if capture(['sudo', '-n', 'systemctl', 'reset-failed', unit + '.service'], timeout=40)[0] == 0:
            echo('OM Hermes: cleared the failed chat unit; its log stays in journalctl -u ' + unit + '.service')


# ---------- entry ----------

def parser():
    ap = argparse.ArgumentParser(prog='omctl host hermes', description=__doc__.splitlines()[0])
    ap.add_argument('action', choices=ACTIONS)
    ap.add_argument('revision', nargs='?')
    ap.add_argument('--json', action='store_true')
    ap.add_argument('--project')
    ap.add_argument('--task')
    import om_hermes_preserve
    om_hermes_preserve.restore_options(ap)
    return ap


def main(argv=None) -> int:
    from om_core import take_apply
    argv = list(sys.argv[1:] if argv is None else argv)
    native = []
    if '--' in argv:
        at = argv.index('--')
        argv, native = argv[:at], argv[at + 1:]
    argv, do_apply = take_apply(argv)
    a = parser().parse_args(argv)
    if a.action != 'chat' and (native or a.project or a.task):
        raise ValueError('--project, --task and native arguments belong to chat only.')
    if a.action != 'restore' and (a.revision or a.import_prepare or a.import_dir or a.target):
        raise ValueError('Only restore takes a REVISION, --import-prepare, --import or --target.')
    if a.json and a.action != 'status':
        raise ValueError('--json is supported for status only.')
    if a.action == 'status':
        m = status_model()
        print(json.dumps(m, indent=2) if a.json else render_status(m))
        return status_exit(m)
    if a.action == 'chat':
        return chat(a.project, a.task, native)
    # Preservation and telegram read root-only settings and keys even to plan; the others need root to act.
    require_host(DEV_HOST, root=do_apply or a.action in ('preserve', 'restore', 'recover', 'telegram'))
    if a.action == 'telegram':
        return telegram(do_apply)
    if a.action == 'start':
        return start(do_apply)
    if a.action == 'stop':
        return stop(do_apply)
    if a.action == 'restart':
        return restart(do_apply)
    if a.action == 'probe':
        if not do_apply:
            echo('Would: renew the real current-boot boundary probe without restarting Hermes or Orca.')
            return 0
        record = renew_boundary(force=True)
        echo('OM Hermes boundary ' + ('PASS' if record['passed'] else 'FAIL') + '; ' + str(hp.BOUNDARY))
        return 0 if record['passed'] else 1
    import om_hermes_preserve as preserve
    if a.action == 'preserve':
        return preserve.preserve_main(do_apply)
    if a.action == 'recover':
        return preserve.recover_main(do_apply)
    return preserve.restore_dispatch(a, do_apply)
