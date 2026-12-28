"""omctl auth check | auth heal [apply]: provider authentication and headless repair.

``check`` uses native status one provider at a time. Codex and Claude answer from local state;
other verifiable adapters ask the provider. ``heal`` plans repairs for unhealthy providers;
``heal apply`` performs those repairs one provider at a time on the owner's own terminal,
re-verifies each, and ends with a full re-check. Healthy logins are never touched.

Credential values never enter argv, output, JSON or logs.
"""
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import fcntl
import os
import pwd
import stat
import subprocess
import sys

import om_auth_registry as reg

MARK = {reg.AUTHENTICATED: '✓', reg.NA: '·', reg.NOT_TESTED: '·', reg.UNREACHABLE: '!'}

#: Outcome vocabulary for heal apply, per provider.
SKIPPED, REPAIRED, CANCELLED, FAILED, STILL_UNHEALTHY, HELD = (
    'skipped', 'repaired', 'cancelled', 'failed', 'still_unhealthy', 'held')


def _mark(state: str) -> str:
    return MARK.get(state, '✕' if state in reg.REPAIRABLE else '!')


def render_check(payload: dict) -> str:
    lines = ['Provider authentication (native status; Codex/Claude local state; credential values are never shown)']
    for r in payload['providers']:
        tail = ' — ' + r['detail'] if r['detail'] else ''
        lines.append(f"{_mark(r['state'])} {r['title']:<14} {r['state']:<16} {r['identity'][:14]:<14} "
                     f"{r['method']}{tail}")
        if r['next'] and not r['healthy']:
            lines.append(f"  next: {r['next']}")
    s = payload['summary']
    lines.append('')
    lines.append(f"{s['healthy']} / {s['applicable']} applicable providers healthy"
                 + (f"; required unhealthy: {', '.join(s['required_unhealthy'])}" if s['required_unhealthy'] else ''))
    if s['repairable']:
        lines.append('Repair: omctl auth heal  (plan), then  omctl auth heal apply  from an owner SSH shell.')
    return '\n'.join(lines)


def plan_step(r: dict) -> dict:
    """Use the registry's shared action and next-guidance policy."""
    return reg.plan_step(r)


def plan(payload: dict) -> dict:
    steps = [plan_step(r) for r in payload['providers']]
    return {'schema': reg.HEAL_SCHEMA, 'mode': 'plan', 'steps': steps, 'check': payload,
            'summary': {'repair': [s['id'] for s in steps if s['action'] == 'repair'],
                        'hold': [s['id'] for s in steps if s['action'] == 'hold'],
                        'skip': [s['id'] for s in steps if s['action'] == 'skip']}}


def render_plan(report: dict) -> str:
    lines = ['AUTH HEAL REPORT' if report['mode'] == 'apply' else 'AUTH HEAL PLAN (read only; nothing changes without apply)']
    for s in report['steps']:
        lines.append(f"{s['action']:<6} {s['title']:<14} {s['state']:<16} {s['repair_kind']}")
        if s['action'] != 'skip' and s['reason']:
            lines.append('       ' + s['reason'])
        if s['action'] == 'repair':
            needs = (['owner terminal'] if s['needs_tty'] else ['owner shell']) + (['secret entry'] if s['needs_secret'] else []) + \
                    (['approval on your workstation'] if s['device_flow'] else [])
            lines.append('       needs: ' + ', '.join(needs) + '; runs: ' + s['command'])
        if 'outcome' in s:
            lines.append('       outcome: ' + s['outcome'])
    if report['mode'] == 'apply':
        lines += ['', render_check(report['check'])]
        return '\n'.join(lines)
    if report['summary']['repair']:
        lines.append('\nRepeat with apply at the end, from a direct owner SSH shell, to repair one provider at a time.')
    else:
        lines.append('\nNothing to repair.')
    return '\n'.join(lines)


def owner_terminal_root_refusal() -> str:
    import om_settings
    linux_user = str(om_settings.core_snapshot()['linux_user'])
    return f'Run omctl auth heal apply as {linux_user}, not root and not through sudo.'


def require_owner_terminal():
    """Refuse before any credential inspection or flow, using kernel context evidence."""
    from om_context import inspect, classify
    import om_settings
    from omctl.model import Refused
    uid, euid = os.getuid(), os.geteuid()
    linux_user = str(om_settings.core_snapshot()['linux_user'])
    try:
        owner = pwd.getpwuid(uid).pw_name == linux_user
    except KeyError:
        owner = False
    if uid != euid or euid == 0 or not owner:
        raise Refused(owner_terminal_root_refusal())
    context = inspect(os.getpid())
    cgroup = context.get('cgroup', '')
    mode = classify(cgroup, context.get('no_new_privileges'), euid)
    service = any(marker in cgroup for marker in ('orca-serve.service', 'om-agent-', 'om-hermes-',
                                                 'om-hermes.service', 'om-admin-'))
    if context.get('error') or service or context.get('no_new_privileges') != 0 or not mode.startswith('ORDINARY LOGIN SESSION'):
        raise Refused('Credential configuration requires the owner shell. Exit the coding sandbox first.')
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise Refused('Authentication repair requires an interactive owner terminal (stdin and stdout).')


def repair_provider(provider):
    """One flow, inherited terminal, no capture, no secret arguments, private new files."""
    require_owner_terminal()
    env = reg.env_for_probe()
    # Device/OOB flows are interactive, even though the preceding probes never are.
    env.pop('CI', None)
    env.pop('GH_PROMPT_DISABLED', None)
    old = os.umask(0o077)
    try:
        if provider.repair.kind == reg.API_KEY_PROMPT:
            import om_auth
            rc = om_auth.main([provider.login, '--replace'])
        else:
            argv = list(provider.repair.argv)
            if argv[0] == 'omctl':
                # The fixed Hermes owner command has its own gateway guard. Never a raw Hermes CLI.
                from om_core import INSTALLED
                argv[0] = str(INSTALLED / 'bin/omctl')
            else:
                argv[0] = reg.executable(provider.id)
            if provider.id == 'vercel':
                argv.append('--non-interactive=false')
            rc = subprocess.run(argv, env=env, cwd=reg.HOME).returncode
        if rc:
            return rc
        for post in provider.repair.post:
            argv = [reg.executable(provider.id), *post[1:]]
            rc = subprocess.run(argv, env=env, cwd=reg.HOME).returncode
            if rc:
                return rc
        if provider.id == 'doctl':
            directory = reg.HOME / '.config/doctl'
            os.chmod(directory, 0o700)
            os.chmod(directory / 'config.yaml', 0o600)
        return 0
    finally:
        os.umask(old)


@contextlib.contextmanager
def apply_lock():
    """An owner-state lock held through all probes, repairs and the final report assembly."""
    from omctl.model import Refused
    path = reg.HOME / '.local/state/om/auth-heal.lock'
    try:
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError as exc:
        raise Refused('Cannot open the owner auth-heal lock: ' + type(exc).__name__) from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise Refused('The auth-heal lock must be an owner-only regular file (mode 600).')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused('Authentication heal is already running in another owner terminal.') from None
        yield
    finally:
        os.close(fd)


def apply() -> dict:
    """Repair sequentially under an exclusive lock; each cancellation skips one provider."""
    require_owner_terminal()
    with apply_lock():
        return _apply_locked()


def _apply_locked() -> dict:
    report = plan(reg.check())
    report['mode'] = 'apply'
    report['initial_check'] = report['check']
    for step in report['steps']:
        if step['action'] != 'repair':
            step['outcome'] = SKIPPED if step['action'] == 'skip' else HELD
            continue
        provider = reg.by_id(step['id'])
        try:
            before = reg.row(provider, reg.probe(provider))
            step['before'] = before
            current = plan_step(before)
            step.update(current)
            if current['action'] != 'repair':
                step['outcome'] = SKIPPED if before['healthy'] else HELD
                continue
            # The fresh check may now need only Git setup rather than a device login.
            if step['repair_action'] == reg.GIT_CREDENTIAL_SETUP:
                provider = dataclasses.replace(provider, repair=reg.Repair(
                    reg.GIT_CREDENTIAL_SETUP, ('gh', 'auth', 'setup-git', '--hostname', 'github.com'),
                    needs_tty=False, note=step['reason']))
            print('\n=== ' + provider.title + ': owner repair ===', file=sys.stderr, flush=True)
            rc = repair_provider(provider)
            step['exit_code'] = rc
            step['outcome'] = CANCELLED if rc in (130, -2) else FAILED if rc else STILL_UNHEALTHY
        except (KeyboardInterrupt, EOFError):
            step['outcome'] = CANCELLED
        except Exception as exc:
            # Exception messages may contain raw provider output or credentials.
            step['outcome'] = FAILED
            step['exception_type'] = type(exc).__name__
        try:
            after = reg.row(provider, reg.probe(provider))
            step['after'] = after
            if after.get('facts', {}).get('exception_type'):
                step['outcome'] = FAILED
                step['exception_type'] = after['facts']['exception_type']
            elif step['outcome'] == STILL_UNHEALTHY and after['healthy']:
                step['outcome'] = REPAIRED
        except (KeyboardInterrupt, EOFError):
            step['outcome'] = CANCELLED
        except Exception as exc:
            step['outcome'] = FAILED
            step['exception_type'] = type(exc).__name__
    report['check'] = _final_check()
    report['summary'] = plan(report['check'])['summary']
    report['summary'].update({name: [s['id'] for s in report['steps'] if s['outcome'] == name]
                             for name in (SKIPPED, REPAIRED, CANCELLED, FAILED, STILL_UNHEALTHY, HELD)})
    report['summary']['required_unhealthy'] = report['check']['summary']['required_unhealthy']
    return report


def _final_check() -> dict:
    """A final sweep still publishes a report if a check is interrupted or raises."""
    try:
        return reg.check()
    except (KeyboardInterrupt, Exception):
        # Normally probe() reduces exceptions itself. Repeat per-provider so interruption
        # cannot discard the final full check or the outcomes already recorded.
        rows = []
        for provider in reg.PROVIDERS:
            try:
                status = reg.probe(provider)
            except (KeyboardInterrupt, EOFError):
                status = reg.Status(provider.id, reg.NOT_TESTED,
                                    required=provider.applicability == reg.REQUIRED,
                                    detail='Final authentication check interrupted.')
            except Exception as exc:
                status = reg.Status(provider.id, reg.NOT_TESTED,
                                    required=provider.applicability == reg.REQUIRED,
                                    detail='Probe error: ' + type(exc).__name__)
            rows.append(reg.row(provider, status))
        return {'schema': reg.CHECK_SCHEMA, 'providers': rows, 'summary': reg.summary(rows)}


def apply_status(report: dict) -> str:
    """An attempted repair that did not succeed must affect apply's exit status."""
    unsuccessful = any(s.get('outcome') in (FAILED, CANCELLED, STILL_UNHEALTHY) for s in report['steps'])
    return 'warn' if unsuccessful or report['check']['summary']['required_unhealthy'] else 'ok'


def main(argv=None) -> int:
    from om_core import take_apply
    from omctl import model
    argv, applied = take_apply(list(sys.argv[1:] if argv is None else argv))
    ap = argparse.ArgumentParser(prog='omctl auth', description=__doc__)
    ap.add_argument('verb', choices=['check', 'heal'])
    ap.add_argument('--json', action='store_true')
    a = ap.parse_args(argv)
    if a.verb == 'check':
        if applied:
            raise model.Usage('apply is not valid for auth check')
        payload = reg.check()
        result = model.Result(status=reg.status_of(payload), data=payload)
        print(model.dumps(model.envelope(result, 'auth check')) if a.json else render_check(payload))
        return result.exit_code()
    if applied:
        report = apply()
    else:
        report = plan(reg.check())
    result = model.Result(status=apply_status(report) if applied else
                          'ok' if not report['summary'].get('repair') and not
                          report['check']['summary']['required_unhealthy'] else 'warn', data=report)
    print(model.dumps(model.envelope(result, 'auth heal')) if a.json else render_plan(report))
    return result.exit_code()


if __name__ == '__main__':
    sys.exit(main())
