"""Detached development release installation and receipt recovery."""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import pathlib
import re
import stat
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile

if __name__ == '__main__':
    lib = pathlib.Path(__file__).resolve().parent
    if lib.name == 'lib':
        sys.path.insert(0, str(lib))
    else:
        # Python puts the job archive first, including its frozen verdict, hold and mail dependencies.
        sys.path.append('/usr/local/lib/om/lib')

import om_core as core

KINDS = ('install',)
PENDING = ('queued', 'running')
COMMIT = re.compile(r'[0-9a-f]{40}\Z')
JOB = re.compile(r'[0-9a-f]{40}-[0-9a-f]{32}\Z')
INSTALL = '/usr/local/bin/omctl'
PROJECT = 'os'
FROZEN_MODULES = (
    'om_admin_fam_pod', 'om_admin_store', 'om_agents', 'om_auto_install',
    'om_auto_install_proof', 'om_browser_instances',
    'om_core', 'om_installed_release', 'om_kit', 'om_owner_pts',
    'om_owner_requests', 'om_phone_cards', 'om_pod_reads', 'om_policy',
    'om_process_tree', 'om_project_contract', 'om_redact', 'om_release_lane',
    'om_review_risk', 'om_roles_thin', 'om_settings', 'om_telegram_relay',
)
BLOCKED_VERSIONS_PATH = pathlib.Path('/var/lib/om/release-blocked-versions.json')
AUTO_NOTICE_PATH = pathlib.Path('/var/lib/om/release-auto-notices.json')
IN_LOCK_PROOF_TIMEOUT_S = 30.0
_BLOCKED_STATUSES = frozenset({'started', 'failed', 'reversed'})


class TransactionChanged(ValueError):
    pass


class InstallLockBusy(ValueError):
    # The protected installer uses this exit code to queue a pre-install retry.
    exit_code = 77


def _management_holder(path, *, proc=pathlib.Path('/proc')):
    from om_roles_thin import _read_bounded_nul_words, process_stat

    try:
        info = os.stat(path, follow_symlinks=False)
        device = (os.major(info.st_dev), os.minor(info.st_dev), info.st_ino)
        for line in (proc / 'locks').read_text().splitlines():
            fields = line.split()
            if len(fields) < 8 or fields[1:4] != ['FLOCK', 'ADVISORY', 'WRITE']:
                continue
            major, minor, inode = fields[5].split(':')
            if (int(major, 16), int(minor, 16), int(inode)) != device:
                continue
            pid = int(fields[4])
            first = process_stat(pid, proc=proc)
            directory = proc / str(pid)
            cgroup = (directory / 'cgroup').read_text()
            units = re.findall(r'(?:^|/)([\w@.\\:-]+\.(?:service|scope))(?=/|\n|$)', cgroup)
            comm = (directory / 'comm').read_text().strip()
            operation = comm if re.fullmatch(r'[\w.-]+', comm) else 'unavailable'
            try:
                words = _read_bounded_nul_words(directory / 'cmdline', 8192)
                # Report known operation names without copying arbitrary arguments into the log.
                for index, word in enumerate(words):
                    executable = pathlib.PurePath(word).name
                    command = tuple(words[index + 1:index + 4])
                    if executable == 'om-monitor' and command[:1] == ('sweep',):
                        operation = 'om-monitor sweep'
                        break
                    if executable == 'omctl' and command in {
                        ('host', 'update', 'apply'), ('host', 'orca', 'update'), ('host', 'orca', 'update-recover'),
                        ('host', 'orca', 'restart'), ('host', 'orca', 'activate'), ('host', 'orca', 'resume-owed'),
                    }:
                        operation = ' '.join((executable, *command))
                        break
            except (OSError, ValueError):
                pass
            if process_stat(pid, proc=proc) == first:
                return pid, first['start_ticks'], units[-1] if units else 'unavailable', operation
    except (OSError, ValueError):
        pass
    return None


@contextlib.contextmanager
def management_lock():
    """Acquire Orca's management lock for a detached release step."""
    from om_orca_update import LOCK, management

    previous, first_seen = None, 0.0
    with contextlib.ExitStack() as stack:
        for _ in range(10):
            holder = _management_holder(LOCK)
            if holder != previous:
                previous, first_seen = holder, time.monotonic()
            try:
                stack.enter_context(management(timeout=60))
                break
            except core.LockBusy:
                continue
        else:
            holder = _management_holder(LOCK)
            detail = 'holder unavailable'
            if holder:
                pid, _, unit, operation = holder
                age = f'observed over {int(time.monotonic() - first_seen)}s' if holder == previous else 'duration unavailable'
                detail = f'unit {unit}, PID {pid}, operation {operation}, {age}'
            raise InstallLockBusy(f'Another operation holds {LOCK} after ten minutes ({detail}).')
        yield


@contextlib.contextmanager
def install_lock(expected_base=None):
    with management_lock():
        if expected_base is not None and clean_install_base() != expected_base:
            raise TransactionChanged('The prior installed release changed before the detached retry acquired the lock.')
        yield


def clean_install_base(target=None):
    """Fingerprint the installed identity and its completed transaction for retry admission."""
    from om_kit import installed_release
    from om_installed_release import SweepEnv, completed_dev_release

    release = installed_release()
    commit = release.get('source_commit')
    if (release.get('state') != 'ok' or not isinstance(commit, str)
            or not COMMIT.fullmatch(commit) or commit == target):
        return None
    receipt = completed_dev_release(SweepEnv(), release)
    if receipt is None or not receipt.get('id'):
        return None
    return hashlib.sha256(json.dumps([release, receipt], sort_keys=True).encode()).hexdigest()


def sudo_lead_run():
    """Recover the invoking Orca pane across sudo's environment and PTY boundary."""
    from om_admin_callers import _verified_standing_caller
    from om_admin_fam_pod import Native
    from om_admin_store import Store
    from om_orca_restart import MAX_ENV
    from om_owner_requests import answer_run, caller_facts, verify_sender
    from om_roles_thin import RoleRecords, _read_bounded_nul_words, admitted_route, process_stat

    owner = core.uidgid()[0]
    pid = os.getppid()
    for _ in range(8):
        row = process_stat(pid)
        if row['uid'] == owner:
            break
        if row['uid'] != 0 or row['parent'] <= 1:
            raise ValueError('Start the detached release step from the bound OS lead pane.')
        pid = row['parent']
    else:
        raise ValueError('Could not identify the owner process invoking the detached release step.')
    facts = caller_facts(pid, owner)
    if facts['who']['kind'] != 'orca-question' or facts['nnp']:
        raise ValueError('Start the detached release step from the bound OS lead pane.')
    words = _read_bounded_nul_words(pathlib.Path('/proc') / str(pid) / 'environ', MAX_ENV)
    handle, pane = ([word[len(key):] for word in words if word.startswith(key)]
                    for key in ('ORCA_TERMINAL_HANDLE=', 'ORCA_PANE_KEY='))
    if len(handle) != 1 or not re.fullmatch(r'term_[A-Za-z0-9-]{1,96}', handle[0]) or len(pane) != 1:
        raise ValueError('The invoking process has no exact Orca pane identity.')
    store = Store()
    roles = RoleRecords(store)
    lead = roles.get('lead', PROJECT, strict=True)
    if not lead or lead.get('state') != 'running' or lead.get('terminal') != handle[0]:
        raise ValueError('The invoking pane is not the recorded os lead.')
    native = Native(PROJECT)
    shown = verify_sender({'handle': handle[0], 'pane': pane[0]}, native)
    run = answer_run(native, handle[0])
    route = admitted_route(lead, store)
    if (not run or lead.get('run') != run or lead.get('host') != 'local'
            or lead.get('worktree') != shown['worktreePath']
            or (lead.get('incarnation') and lead['incarnation'] != shown['incarnationId'])
            or lead.get('effective_route') != route or route.get('agent') != shown['agentIdentity']):
        raise ValueError('The invoking pane is no longer the live lead with a bound Orca Run.')
    _verified_standing_caller(lead, peer_pid=pid, pane=pane[0])
    if roles.get('lead', PROJECT, strict=True) != lead or process_stat(pid) != row:
        raise ValueError('The lead or invoking process changed during release job admission.')
    return run


def _directory(kind):
    if kind not in KINDS:
        raise ValueError('Unknown release job kind.')
    base = core.VAR
    return base / 'release-jobs' / kind


def _record(kind, ident):
    if not JOB.fullmatch(ident):
        raise ValueError('Invalid release job id.')
    return _directory(kind) / (ident + '.json')


def is_install_worker(argv):
    """Recognize the archive invocation used by the detached install unit."""
    if len(argv) != 5 or argv[1:3] != ['run', 'install'] or not JOB.fullmatch(argv[3]):
        return False
    return pathlib.Path(argv[0]) == _record('install', argv[3]).with_suffix('.pyz')


def _read(path):
    with path.open() as stream:
        return json.load(stream)


def _save(job, **changes):
    job.update(changes)
    path = _record(job['kind'], job['id'])
    core.atomic(path, json.dumps(job) + '\n', 0o640)
    os.chown(path, 0, core.uidgid()[1])
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _unit(kind):
    return 'om-release-' + kind + '.service'


def _active(kind):
    result = subprocess.run(
        ['/usr/bin/systemctl', 'show', _unit(kind), '--property=LoadState,ActiveState,Job,Description', '--all'],
        capture_output=True,
        text=True, timeout=10)
    unit = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
    state = unit.get('ActiveState')
    if not unit.get('Job') and (unit.get('LoadState') == 'not-found'
                                or (result.returncode == 0 and state in ('inactive', 'failed'))):
        return None
    if result.returncode or (not unit.get('Job') and state not in ('activating', 'active', 'deactivating', 'reloading')):
        raise ValueError('Cannot determine the release job unit state.')
    identity = unit.get('Description', '').removeprefix('OS release job ')
    if not JOB.fullmatch(identity):
        raise ValueError('Cannot identify the active release job receipt.')
    return identity


def _jobs(kind, commit='*'):
    return sorted((_read(path) for path in _directory(kind).glob(f'{commit}-*.json')),
                  key=lambda job: job['created'], reverse=True)


def _reported(job, active):
    if job['state'] == 'queued' and job['id'] == active:
        return {**job, 'state': 'starting'}
    if job['state'] == 'running' and job['id'] != active:
        current = _read(_record(job['kind'], job['id']))
        if current['state'] not in PENDING:
            return current
        return {**job, 'state': 'interrupted'}
    return job


def status(kinds=KINDS):
    rows = []
    for kind in kinds:
        jobs = _jobs(kind)
        if any(job['state'] in PENDING for job in jobs):
            try:
                active = _active(kind)
            except (OSError, ValueError, subprocess.SubprocessError):
                rows.extend({**job, 'unit_state': 'unavailable'} for job in jobs)
            else:
                rows.extend(_reported(job, active) for job in jobs)
        else:
            rows.extend(jobs)
    return rows


@contextlib.contextmanager
def _admission(kind):
    path = _directory(kind)
    path.mkdir(parents=True, exist_ok=True, mode=0o750)
    # The owner can read root receipts and logs. Only root controls the system unit and its input.
    gid = core.uidgid()[1]
    os.chown(path.parent, 0, gid)
    path.parent.chmod(0o750)
    os.chown(path, 0, gid)
    path.chmod(0o2750)
    fd = os.open(path / 'start.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'r+') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError(f'Another detached {kind} start is being admitted. Check status.') from None
        yield


def _unit_args(kind, ident, run, action):
    script = _record(kind, ident).with_suffix('.pyz')
    entry = ['/usr/bin/python3', '-IB', str(script)]
    stop = ' '.join([*entry, 'finish', kind, ident, run])
    return ['/usr/bin/systemd-run', '--quiet', '--no-block', '--collect',
            '--service-type=exec', '--unit=' + _unit(kind), '--slice=om-workloads.slice',
            '--description=OS release job ' + ident,
            '--working-directory=/', '--property=StandardInput=null', '--property=UMask=0022',
            '--property=RuntimeMaxSec=7200', '--property=ExecStopPost=' + stop,
            '--', *entry, action, kind, ident, run]


def _submit(job, action='run'):
    kind, ident, run = (job[key] for key in ('kind', 'id', 'run'))
    argv = _unit_args(kind, ident, run, action)
    try:
        result = subprocess.run(argv, check=False, timeout=30)
    except subprocess.TimeoutExpired:
        return {'ok': False, 'reason': 'Unit start reply was lost. Check status.', 'job': job}
    if result.returncode:
        return {'ok': False, 'reason': 'systemd did not confirm unit admission. Check status.', 'job': job}
    return {'ok': True, 'job': job}


def _snapshot(script):
    source = pathlib.Path(__file__).resolve().parent
    with tempfile.NamedTemporaryFile(dir=script.parent, prefix='.release-worker-', delete=False) as f:
        temporary = pathlib.Path(f.name)
        try:
            with zipfile.ZipFile(f, 'w', compression=zipfile.ZIP_DEFLATED) as worker:
                worker.write(__file__, '__main__.py')
                worker.write(__file__, 'om_release_jobs.py')
                for name in FROZEN_MODULES:
                    worker.write(source / (name + '.py'), name + '.py')
            f.flush()
            os.fsync(f.fileno())
            os.replace(temporary, script)
        finally:
            temporary.unlink(missing_ok=True)


def _queue(kind, commit, run, **details):
    ident = commit + '-' + uuid.uuid4().hex
    log = _record(kind, ident).with_suffix('.log')
    fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)
    try:
        os.fchmod(fd, 0o640)
    finally:
        os.close(fd)
    job = {'id': ident, 'kind': kind, 'commit': commit, 'run': run, 'log': str(log),
           'created': time.time(), 'state': 'queued', 'step': 'unit start', **details}
    # Pin the code for this service and its exit hook before an install can replace the kit.
    _snapshot(_record(kind, ident).with_suffix('.pyz'))
    _save(job)
    return job


def queue_install_relaunch(commit, ident, base):
    """Stage an unclaimed retry when the protected child refused the lock."""
    if (not base or not commit or not COMMIT.fullmatch(commit)
            or not ident or not JOB.fullmatch(ident) or not ident.startswith(commit + '-')):
        return False
    with _admission('install'):
        previous = _jobs('install', commit)
        if (not previous or previous[0]['id'] != ident or _active('install') != ident
                or previous[0]['state'] != 'running' or previous[0]['step'] != 'install'
                or previous[0].get('resumes') or previous[0].get('mode') == 'unattended'
                or clean_install_base(commit) != base):
            return False
        # The next detached install request can pick up the queued launch.
        # The old worker is still responsible for finishing and mailing its own failed receipt.
        _queue('install', commit, previous[0]['run'], expected_base=base)
        return True


def start(kind, commit, run, *, retry=None):
    if not COMMIT.fullmatch(commit):
        raise ValueError('Supply the full release commit.')
    if not re.fullmatch(r'run_[A-Za-z0-9_-]{1,96}', run):
        raise ValueError('The caller has no verified Orca Run.')
    if kind not in KINDS:
        raise ValueError('Unknown release job kind.')
    if os.geteuid() != 0:
        raise ValueError('Run detached install with sudo.')
    with _admission(kind):
        active = _active(kind)
        jobs = _jobs(kind, commit)
        previous = jobs[0] if jobs else None
        if active:
            return {'ok': False, 'reason': f'A detached {kind} job already owns the unit.',
                    'job': _read(_record(kind, active))}
        if previous and (not retry or previous.get('resumes') == retry):
            previous = _read(_record(kind, previous['id']))
            if previous['state'] == 'queued':
                # The worker must durably claim the receipt before any effect. An
                # earlier submission reaching PID 1 late can only claim it once.
                return _submit(previous)
            if previous['state'] == 'passed':
                receipt = _installed_transaction(commit)
                if not receipt or not previous.get('transaction') or previous['transaction'] != receipt.get('id'):
                    return {'ok': False, 'reason': 'Cannot verify the previous job against the current installation.',
                            'job': {**previous, 'state': 'superseded' if receipt else 'unverified'}}
            if _needs_mail(previous):
                return _submit(previous, 'finish')
            return {'ok': previous['state'] == 'passed', 'job': _reported(previous, None)}
        if retry:
            if (kind != 'install' or not previous or previous['id'] != retry
                    or previous.get('retry') != _retry_command(previous)):
                raise ValueError('Resume the exact latest detached install that reports pending work.')
        details = {}
        if retry:
            details.update(resumes=retry, transaction=previous['transaction'],
                           controller_units=previous.get('controller_units', []),
                           projects_checked=previous.get('projects_checked', False))
            if previous.get('prior_version'):
                details['prior_version'] = previous['prior_version']
            if previous.get('prior_commit'):
                details['prior_commit'] = previous['prior_commit']
            if details['projects_checked'] and previous.get('project_advisory'):
                details['project_advisory'] = previous['project_advisory']
        else:
            from om_kit import installed_release
            prior = installed_release()
            if isinstance(prior, dict) and prior.get('state') == 'ok':
                if prior.get('version'):
                    details['prior_version'] = prior['version']
                if prior.get('source_commit'):
                    details['prior_commit'] = prior['source_commit']
        return _submit(_queue(kind, commit, run, **details))


def _execute(job, step, argv, *, env=None):
    _save(job, step=step)
    print('Release job step ' + step, flush=True)
    return subprocess.run(argv, stdin=subprocess.DEVNULL, env=env, check=False).returncode


def _retry_command(job):
    return (f"sudo omctl host update apply --no-pull --commit {job['commit']} --yes --detach "
            f"--resume-job {job['id']}")


def _installed_transaction(commit):
    from om_kit import installed_release
    from om_installed_release import SweepEnv, completed_dev_release

    release = installed_release()
    if release.get('state') != 'ok' or release.get('source_commit') != commit:
        return None
    receipt = completed_dev_release(SweepEnv(), release)
    if receipt and str(release.get('version')).startswith('0.'):
        # A detached OS install must read back the same archive the transaction promoted.
        digest = release.get('manifest_digest')
        if (not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest)
                or receipt.get('manifest_sha256') != digest):
            return None
    return receipt


def _completed_transaction(commit):
    """Read the completed dev transaction before release-sweep-ready.json is written."""
    receipt = _installed_transaction(commit)
    if receipt is not None:
        return receipt
    import om_release_lane as lane
    lstate, ldata = lane.read_record()
    if lstate != 'good' or ldata.get('status') not in ('FORWARD', 'ACCEPT'):
        if not (lane.INSTALL_LANE_ENABLED and lstate == 'missing'):
            return None
    from om_kit import installed_release
    from om_installed_release import SweepEnv, _completed_dev_tx

    release = installed_release()
    if release.get('state') != 'ok' or release.get('source_commit') != commit:
        return None
    receipt = _completed_dev_tx(SweepEnv(), release)
    if receipt and str(release.get('version')).startswith('0.'):
        digest = release.get('manifest_digest')
        if (not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest)
                or receipt.get('manifest_sha256') != digest):
            return None
    return receipt


def _job_owns_lane(job, ldata) -> bool:
    """True when this job owns the lane record (by proven transaction id, else owner_job_id)."""
    if job.get('transaction'):
        return ldata.get('transaction_id') == job['transaction']
    return bool(job.get('id')) and ldata.get('owner_job_id') == job['id']


def _install(job):
    from om_release import CONTROLLER_UNITS
    # Pre-import om_orca_update before swap so post-swap management_lock never mixes new code with frozen modules.
    import om_orca_update  # noqa: F401
    from om_hold import StageDHoldError

    job.pop('lane_awaiting_resume', None)
    job.pop('child_exit', None)
    commit = job['commit']
    receipt = _completed_transaction(commit)
    if job.get('expected_base') and receipt is not None:
        raise TransactionChanged('The requested release was installed before the detached retry started.')
    if not job.get('resumes') and receipt is None:
        if not job.get('prior_version'):
            from om_kit import installed_release
            prior = installed_release()
            if isinstance(prior, dict) and prior.get('state') == 'ok':
                _save(job, prior_version=prior.get('version') or '', prior_commit=prior.get('source_commit') or '')
        expected = job.get('expected_base')
        env = {**os.environ, 'OM_DETACHED_RELEASE': '1', 'OM_RELEASE_JOB_ID': job['id']}
        env.pop('OM_RELEASE_RETRY_BASE', None)
        if expected is not None:
            env['OM_RELEASE_RETRY_BASE'] = expected
        apply_argv = [INSTALL, 'host', 'update', 'apply', '--no-pull', '--commit', commit, '--yes']
        if job.get('mode') == 'unattended':
            apply_argv.append('--unattended')
        rc = _execute(job, 'install', apply_argv, env=env)
        if rc:
            job['child_exit'] = rc
            _install_failure(job, rc)
            return rc
    _save(job, step='release.json readback')
    if job.get('resumes'):
        _require_transaction(receipt, job['transaction'])
    elif receipt is None:
        receipt = _completed_transaction(commit)
        for _ in range(5):
            if receipt is not None:
                break
            time.sleep(1)
            receipt = _completed_transaction(commit)
    if receipt is None:
        raise ValueError('The installed release or its D24 completion marker did not match the requested commit.')
    pinned = job.get('transaction') or receipt['id']
    _require_transaction(receipt, pinned)
    print(f"Installed release {receipt['to_version']} at {commit}.", flush=True)
    controllers = set(CONTROLLER_UNITS)
    owed = _controller_debt(receipt, controllers)
    retry_units = sorted(set(job.get('controller_units', [])).intersection(owed)) if job.get('resumes') else owed
    _save(job, transaction=pinned, controller_units=retry_units, retry=_retry_command(job))
    if _hermes_pending(job, receipt):
        job['lane_awaiting_resume'] = True
        if owed:
            print('Also awaiting controller activation: ' + ', '.join(owed), flush=True)
        return 1
    if job.get('resumes') and retry_units:
        _save(job, step='controller restart')
        try:
            _retry_controllers(job)
        except StageDHoldError as error:
            job['lane_awaiting_resume'] = True
            _save(job, state='held')
            print(str(error), flush=True)
            return 1
        receipt = _completed_transaction(commit)
        _require_transaction(receipt, pinned)
        owed = _controller_debt(receipt, controllers)
        _save(job, controller_units=owed)
    if owed:
        job['lane_awaiting_resume'] = True
        step = owed[0] + ' restart'
        services = receipt['services']
        state = 'failed' if any(services[unit]['state'] == 'failed' for unit in owed) else 'held'
        _save(job, state=state, step=step)
        for unit in owed:
            print(services[unit].get('detail') or f'{unit} activation is outstanding.', flush=True)
        return 1
    for unit, result in (receipt.get('browser_controllers') or {}).items():
        if result.get('state') in ('pending', 'unknown'):
            print(f"{unit} controller age: {result.get('detail') or result['state']}", flush=True)
            if result.get('command'):
                print('When ready: ' + result['command'], flush=True)
    if not job.get('projects_checked'):
        rc = _check_projects(job)
        if rc:
            return rc
        _save(job, projects_checked=True)
    rc = _check_capabilities(job)
    if rc:
        return rc
    _save(job, step='release.json and transaction recheck')
    _require_transaction(_installed_transaction(commit), pinned)
    _save(job, retry=None)
    return 0


def _controller_debt(receipt, controllers):
    services = receipt.get('services') or {}
    return sorted(unit for unit in controllers if services.get(unit, {}).get('state') in ('deferred', 'pending', 'failed'))


def _require_transaction(receipt, expected):
    if receipt is None or receipt.get('id') != expected:
        raise TransactionChanged('The installed release transaction changed. Inspect release status.')


def _hermes_pending(job, receipt):
    hermes = receipt.get('hermes') or {}
    if not hermes.get('pending'):
        if hermes.get('state') in ('current', 'newer-installed'):
            print('Hermes unchanged.', flush=True)
        return False
    if job.get('resumes') and _hermes_activation_verified(receipt):
        return False
    _save(job, state='held', step='Hermes activation')
    print('HERMES ACTIVATION PENDING. Use the existing maintenance procedure.', flush=True)
    return True


def _hermes_activation_verified(receipt):
    from datetime import datetime
    from om_hermes_update import _started_at, installed, management, read_journal, running, staged

    try:
        with management():
            journal = read_journal()
            current = installed() or {}
            live = running()
            expected = receipt['hermes'].get('identity') or current.get('identity')
            staged_at = next((phase['finished_at'] for phase in receipt.get('phases', [])
                              if phase['name'] == 'hermes-stage' and phase.get('finished_at')), receipt['completed_at'])
            return (bool(expected) and current.get('identity') == expected == live.get('identity')
                    and live.get('state') == 'active' and staged() is None
                    and (journal is None or journal['phase'] == 'accepted')
                    and _started_at(live['pid']) >= datetime.fromisoformat(staged_at).timestamp())
    except (KeyError, OSError, TypeError, ValueError):
        return False


def _retry_controllers(job):
    from om_release import (Transaction, activate_changed_services, browser_controller_restarts,
                            _record_controller_activation)
    from om_hold import assert_no_hold

    with management_lock():
        assert_no_hold('release.controller.retry')
        receipt = _completed_transaction(job['commit'])
        tx = Transaction.load()
        _require_transaction(receipt, job['transaction'])
        if tx is None or tx.id != job['transaction']:
            raise TransactionChanged('The install receipt changed. Inspect release status.')
        # Keep the completed install and its D24 marker. Only outstanding service activations are attempted.
        owed = set(job['controller_units'])
        eligible = {unit for unit in owed if tx.services.get(unit, {}).get('state') != 'restarted'}
        prev_detached = os.environ.get('OM_DETACHED_RELEASE')
        prev_job_id = os.environ.get('OM_RELEASE_JOB_ID')
        job_id = job.get('id') if isinstance(job, dict) else None
        try:
            os.environ['OM_DETACHED_RELEASE'] = '1'
            if isinstance(job_id, str) and job_id:
                os.environ['OM_RELEASE_JOB_ID'] = job_id
            else:
                os.environ.pop('OM_RELEASE_JOB_ID', None)
            activate_changed_services(tx, [], None, only=eligible)
        finally:
            if prev_detached is None:
                os.environ.pop('OM_DETACHED_RELEASE', None)
            else:
                os.environ['OM_DETACHED_RELEASE'] = prev_detached
            if prev_job_id is None:
                os.environ.pop('OM_RELEASE_JOB_ID', None)
            else:
                os.environ['OM_RELEASE_JOB_ID'] = prev_job_id
        tx.browser_controllers = browser_controller_restarts()
        _record_controller_activation(tx, only=eligible)
        tx.save()


def _settle_job_lane_on_failure(job, *, child_exit=None, reason=None):
    """Settle any unsettled lane record owned by this job after a non-owed exit or exception."""
    import om_release_lane as lane
    lstate, ldata = lane.read_record()
    if lstate != 'good' or not _job_owns_lane(job, ldata) or ldata.get('status') in lane.SETTLED | {'RESTORE'}:
        return
    pending_recover = None
    try:
        with management_lock():
            lstate, ldata = lane.read_record()
            if lstate != 'good' or not _job_owns_lane(job, ldata) or ldata.get('status') in lane.SETTLED | {'RESTORE'}:
                return
            if child_exit is not None:
                from om_release import Transaction
                tx = Transaction.load()
                matching_tx = tx if (tx is not None and tx.id == ldata.get('transaction_id')) else None
                if matching_tx is not None and matching_tx.status == 'complete':
                    hold_reason = ('pending_activation_unknown' if matching_tx.pending_activation_unknown
                                   else 'config_drift' if not matching_tx.config_reconciled else 'apply_nonzero')
                    lane.settle_hold(ldata, hold_reason)
                    _save(job, retry=None,
                          lane_note=f"Lane settled HOLD ({hold_reason}). Fix the cause and re-run sudo omctl host update apply.")
                else:
                    settled = lane.evaluate_and_settle(ldata, tx=matching_tx, child_exit=child_exit)
                    if settled.get('recovery') == 'restore_intent_recorded':
                        pending_recover = settled
                    elif settled.get('status') == 'HOLD':
                        hold_reason = settled.get('reason') or 'verdict_held'
                        _save(job, retry=None,
                              lane_note=f"Lane settled HOLD ({hold_reason}). Fix the cause and re-run sudo omctl host update apply.")
            else:
                hold_reason = reason or 'worker_failed'
                lane.settle_hold(ldata, hold_reason)
                _save(job, retry=None,
                      lane_note=f"Lane settled HOLD ({hold_reason}). Fix the cause and re-run sudo omctl host update apply.")
    except Exception as error:
        _save(job, lane_note=f'Lane settlement error: {type(error).__name__}: {error}'[:160])
        return
    if pending_recover is not None:
        res = lane.run_pending_recover(pending_recover)
        cmd = res.get('recovery_command') or ''
        if res.get('status') == 'RESTORE':
            msg = f"Recovery left in RESTORE ({res.get('code') or 'incomplete'}). Run: {cmd}" if cmd else f"Recovery left in RESTORE ({res.get('code') or 'incomplete'})."
            _save(job, state='held', first_failure=msg[:300])


def _install_failure(job, code):
    from om_manage import DetachedConfirmationRequired

    for phrase, exit_code in DetachedConfirmationRequired.exit_codes.items():
        if code == exit_code:
            _save(job, state='held', step=phrase)
            return


def _check_projects(job):
    from om_project_contract import ADVISORY, FAIL, SEVERITY, Finding, render
    from om_redact import sanitize

    _save(job, step='projects check')
    print('Release job step projects check', flush=True)
    result = subprocess.run(core.as_owner([INSTALL, 'projects', 'check', '--json']), stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, text=True, check=False)
    try:
        report = json.loads(result.stdout)
        if report['schema_version'] != 2 or not isinstance(report['findings'], list):
            raise ValueError('unexpected report schema')
        findings = [Finding(**row) for row in report['findings']]
        print(render(findings), flush=True)
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError(f'The project check did not return a usable report (exit {result.returncode}).') from error

    blocked = next((finding for finding in findings if finding.status == FAIL or finding.blocks), None)
    if blocked is not None:
        scope = ' (blocks ' + ', '.join(blocked.blocks) + ')' if blocked.blocks else ''
        detail = sanitize(f'{blocked.id}: {blocked.detail}{scope}')[0]
        _save(job, first_failure=' '.join(detail.split())[:300])
        return result.returncode if result.returncode >= 1 else 1
    if result.returncode not in (0, 1):
        return result.returncode
    if result.returncode == 1:
        advisory = next((finding for finding in findings
                         if finding.domain != ADVISORY and SEVERITY[finding.status] == 1), None)
        if advisory is not None:
            detail = sanitize(f'{advisory.status} {advisory.id}: {advisory.detail}')[0]
            _save(job, project_advisory=' '.join(detail.split())[:300])
        print('Project check reported advisories. Continuing to lead capability readback.', flush=True)
    return 0


def _check_capabilities(job):
    import om_release_lane as lane
    from om_owner_requests import SOCKET
    from om_release import (RECORD, RECORD_LIMIT, Transaction, _seat_admission_peer,
                            read_release_receipt, record_rollback_retention, write_sweep_ready)
    from om_telegram_relay import exchange

    _save(job, step='tasks operation capabilities')
    pending_recover = None
    with management_lock():
        _require_transaction(_completed_transaction(job['commit']), job['transaction'])
        tx_raw = read_release_receipt(RECORD, expected_uid=0, limit=RECORD_LIMIT)
        _require_transaction(tx_raw, job['transaction'])
        tx_raw['seat_admission_peer'] = {**_seat_admission_peer(os.getpid()), 'lead_run': job['run']}
        core.atomic(RECORD, json.dumps(tx_raw, indent=2) + '\n', 0o644)
        cap_result = {}

        def check_admission():
            nonlocal cap_result
            try:
                cap_result = exchange(SOCKET, {'v': 1, 'op': 'operation.capabilities'}, timeout=60)
            except ValueError:
                cap_result = {'ok': False, 'message': 'The installed OS admission socket returned a malformed reply.'}
                return 'unknown', 'capabilities_admission_unreadable'
            except OSError:
                cap_result = {'ok': False, 'message': 'The installed OS admission socket did not answer.'}
                return 'fail', 'capabilities_admission_failed'
            if cap_result.get('ok') is True and isinstance(cap_result.get('capabilities'), list):
                return 'pass', 'capabilities_admission_ok'
            return 'fail', 'capabilities_admission_failed'

        lane_completed = False
        lane_held = False
        try:
            tx = Transaction.load()
            rec = lane.load()
            if rec is not None and rec.get('transaction_id') == job['transaction'] and rec.get('status') not in lane.SETTLED:
                settled = lane.evaluate_and_settle(rec, tx=tx, check_admission=check_admission)
                if settled.get('recovery') == 'restore_intent_recorded':
                    pending_recover = settled
                passed = settled.get('status') == 'COMPLETE'
                lane_completed = passed
                reason = settled.get('reason') or ''
                unrelated = (settled.get('record') or {}).get('unrelated_failed_units') or []
                held = settled.get('status') == 'HOLD'
                lane_held = held
            elif tx is not None and lane.INSTALL_LANE_ENABLED:
                res = lane.verify_installed(tx, check_admission=check_admission)
                passed = res.get('outcome') == 'pass'
                reason = res.get('reason') or ''
                unrelated = res.get('unrelated_failed_units') or []
                held = res.get('outcome') == 'unknown'
            else:
                st, reason = check_admission()
                passed, unrelated, held = st == 'pass', [], False
        finally:
            tx_raw['seat_admission_peer'] = None
            core.atomic(RECORD, json.dumps(tx_raw, indent=2) + '\n', 0o644)
        if unrelated:
            _save(job, unrelated_failed_units=unrelated)
        if not passed and pending_recover is None:
            detail = cap_result.get('message') if reason in ('capabilities_admission_failed', 'capabilities_admission_unreadable') else reason
            print(detail or 'Unified release verdict failed.', file=sys.stderr, flush=True)
            if lane_held:
                _save(job, state='held', retry=None,
                      first_failure=(detail or reason or 'verdict_held')[:300],
                      lane_note=f"Lane settled HOLD ({reason or 'verdict_held'}). Fix the cause and re-run sudo omctl host update apply.")
            elif held:
                _save(job, state='held', first_failure=(detail or reason or 'verdict_held')[:300])
            return 1
        if passed and tx is not None:
            tx.seat_admission_peer = None
            updated_raw = False
            if lane_completed:
                record_rollback_retention(tx, core.INSTALLED, core.ROLLBACK, save_tx=False)
                if tx.rollback_retention is not None:
                    tx_raw['rollback_retention'] = tx.rollback_retention
                    updated_raw = True
            if tx.installed_release_changed and tx_raw.get('install_receipt_at') is None:
                tx_raw['install_receipt_at'] = tx_raw.get('completed_at') or tx.completed_at
                tx.install_receipt_at = tx_raw['install_receipt_at']
                updated_raw = True
            if updated_raw:
                core.atomic(RECORD, json.dumps(tx_raw, indent=2) + '\n', 0o644)
            write_sweep_ready(tx, save_tx=False)
            if BLOCKED_VERSIONS_PATH.parent.exists() and os.access(BLOCKED_VERSIONS_PATH.parent, os.W_OK):
                if job.get('mode') == 'unattended':
                    try:
                        if not settle_blocked_version(tx.to_version, succeeded=True, commit=tx.source_commit or '',
                                                      path=BLOCKED_VERSIONS_PATH, expected_uid=os.geteuid()):
                            print(f'Blocked-versions record {BLOCKED_VERSIONS_PATH} is unreadable; version {tx.to_version} remains unsettled.', flush=True)
                    except (ValueError, OSError):
                        print(f'Blocked-versions record {BLOCKED_VERSIONS_PATH} could not be updated; version {tx.to_version} remains unsettled.', flush=True)
                else:
                    note = reconcile_ordinary_blocked_versions(
                        job.get('prior_version') or tx.from_version, tx.to_version,
                        prior_commit=job.get('prior_commit') or '',
                        path=BLOCKED_VERSIONS_PATH, expected_uid=os.geteuid())
                    if note:
                        print(note, flush=True)
        failed_ver = (tx.to_version if tx is not None else None) or (
            ((pending_recover.get('record') or {}).get('candidate') or {}).get('version')
            if isinstance(pending_recover, dict) else None)
    if pending_recover is not None:
        res = lane.run_pending_recover(pending_recover)
        if res.get('status') in ('FAILED_RESTORED', 'FAILED') and failed_ver:
            if BLOCKED_VERSIONS_PATH.parent.exists() and os.access(BLOCKED_VERSIONS_PATH.parent, os.W_OK):
                try:
                    with management_lock():
                        settled = settle_blocked_version(
                            failed_ver, succeeded=False, commit=job.get('commit') or '',
                            reason='automatic_return', path=BLOCKED_VERSIONS_PATH, expected_uid=os.geteuid())
                    if not settled:
                        print(f'Blocked-versions record {BLOCKED_VERSIONS_PATH} is unreadable; failed version {failed_ver} remains unsettled.', flush=True)
                except (ValueError, OSError):
                    print(f'Blocked-versions record {BLOCKED_VERSIONS_PATH} could not be updated; failed version {failed_ver} remains unsettled.', flush=True)
        cmd = res.get('recovery_command') or ''
        if res.get('status') == 'RESTORE':
            msg = f"Recovery left in RESTORE ({res.get('code') or 'incomplete'}). Run: {cmd}" if cmd else f"Recovery left in RESTORE ({res.get('code') or 'incomplete'})."
            _save(job, state='held', first_failure=msg[:300])
        else:
            _save(job, state='failed', first_failure=(f"Automatic return settled {res.get('status')}: {res.get('reason') or ''}").strip()[:300])
        return 1
    if cap_result:
        print(json.dumps(cap_result, indent=2), flush=True)
        print(f"Unified verdict passed ({len(cap_result.get('capabilities', []))} capabilities).", flush=True)
    return 0


def _tail(job):
    try:
        with open(job['log'], 'rb') as log:
            log.seek(max(0, os.fstat(log.fileno()).st_size - 4096))
            text = log.read(4096).decode(errors='replace')
    except OSError:
        return 'Log tail unavailable.'
    from om_redact import sanitize
    return sanitize(text)[0][-1500:].strip()


def _mail_summary(job, state):
    lines = [f"{job['kind']} {job['commit']} {state} at {job['step']}."]
    first_failure = job.get('first_failure')
    if first_failure:
        lines.append('First FAIL: ' + first_failure)
    elif state == 'failed':
        detail = _log_summary(job)
        if detail:
            lines.append('First FAIL: ' + detail)
    if job.get('project_advisory'):
        lines.append('Project check: ' + job['project_advisory'])
    if job.get('unrelated_failed_units'):
        lines.append('Unrelated failed units after install: ' + ', '.join(job['unrelated_failed_units']))
    if job.get('lane_note'):
        lines.append(job['lane_note'])
    return '\n'.join(lines)


def _log_summary(job):
    from om_redact import ANSI, sanitize

    marker = r'^\s*(?:=+\s*)?(?:FAIL(?:ED)?|ERROR)(?=[:\s])'
    try:
        with open(job['log'], encoding='utf-8', errors='replace') as log:
            for line in log:
                line = ANSI.sub('', line).strip()
                if re.match(marker, line):
                    return sanitize(line.strip('= '))[0][:300]
    except OSError:
        pass  # The outcome and step remain available from the receipt.
    return ''


def _run(job):
    if job['state'] != 'queued':
        # A repeated submission can arrive after the original unit already
        # finished. Its stop hook still uses the same completion receipt.
        return 0
    _save(job, state='running')
    try:
        if job['kind'] != 'install':
            raise ValueError('Unknown release job kind.')
        code = _install(job)
    except TransactionChanged as error:
        print(str(error), file=sys.stderr, flush=True)
        _save(job, retry=None)
        code = 1
    except (ImportError, SyntaxError) as error:
        print(str(error), file=sys.stderr, flush=True)
        _save(job, state='held', first_failure=f'Installed module unreadable ({error})'[:300])
        code = 1
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(str(error), file=sys.stderr, flush=True)
        if isinstance(error, InstallLockBusy):
            job['child_exit'] = InstallLockBusy.exit_code
        code = 1
    if code != 0 and not job.get('lane_awaiting_resume') and job.get('child_exit') != InstallLockBusy.exit_code:
        _settle_job_lane_on_failure(job, child_exit=job.get('child_exit'), reason=job.get('step'))
    if job['state'] == 'running':
        job['state'] = 'passed' if code == 0 else 'failed'
    _save(job, exit=code)
    return code


def _needs_mail(job):
    return job['state'] != 'queued' and job.get('mail') in (None, 'sending', 'unconfirmed')


def reconcile_mail(kind):
    """Retry one stranded stop-hook send without replaying the release step."""
    if not _directory(kind).is_dir():
        return
    with _admission(kind):
        if _active(kind):
            return
        pending = [job for job in _jobs(kind) if _needs_mail(job)]
        if pending:
            job = min(pending, key=lambda row: row.get('mail_attempt', row['created']))
            _finish(job, timeout=5)


def _director_fallback_run():
    try:
        from om_admin_store import Store
        from om_roles_thin import RoleRecords
        row = RoleRecords(Store()).get('director', PROJECT, strict=True)
        if isinstance(row, dict) and row.get('state') == 'running' and isinstance(row.get('run'), str):
            return row['run']
    except Exception:
        pass
    return None


def _reconcile_interrupted_lane(job):
    """Under a single nonblocking lock (frozen om_core only), reconcile only this job's lane record."""
    try:
        import om_release_lane as lane
        with core.lock(core.LOCKS['orca'], timeout=0):
            lstate, ldata = lane.read_record()
            if lstate == 'missing':
                return ''
            if lstate == 'good' and not _job_owns_lane(job, ldata):
                return ''
            report = lane.reconcile_interrupted()
            return ('Recovery command: ' + report['recovery_command']) if isinstance(report, dict) and report.get('recovery_command') else ''
    except Exception as error:
        if isinstance(error, (BlockingIOError, core.LockBusy)) or 'Another operation' in str(error) or 'management lock' in str(error):
            return 'Lane record left untouched: transaction lock is held by another operation.'
        return f'Lane reconciliation error: {type(error).__name__}: {error}'[:160]


def _finish(job, *, timeout=30):
    # ExecStopPost runs even when the worker is killed. Mark the send before dispatch,
    # and use the job UUID as Orca's request id so a replay describes the same mail.
    mail = job.get('mail')
    if mail and mail not in ('sending', 'unconfirmed'):
        return 0
    state = 'interrupted' if job['state'] in PENDING else job['state']
    if state == 'interrupted':
        note = _reconcile_interrupted_lane(job)
        if note:
            job['lane_note'] = note
    notice = job.get('notice')
    if notice is None:
        try:
            import om_release_lane as lane
            lstate, ldata = lane.read_record()
            st = ldata.get('status') if lstate == 'good' else None
            if st and _job_owns_lane(job, ldata) and st not in ('PREPARE', 'FORWARD', 'ACCEPT', 'COMPLETE'):
                job['retry'] = None
                cmd = lane._effective_recovery_command(ldata) or ''
                job['lane_note'] = (f"Lane settled HOLD ({ldata.get('reason') or 'unknown'}). Fix the cause and re-run sudo omctl host update apply." if st == 'HOLD'
                                    else (f'Recovery left in RESTORE. Run: {cmd}' if cmd else 'Recovery left in RESTORE.') if st == 'RESTORE'
                                    else 'The earlier version is back.' if st == 'FAILED_RESTORED'
                                    else f"Lane settled {st} ({ldata.get('reason') or 'unknown'}). See docs/run/MAINTAIN.md.")
        except Exception:
            pass
        retry = '\nRetry when clear: ' + job['retry'] if job.get('retry') else ''
        notice = {'subject': f"OS {job['kind']} {state}",
                  'body': (f"{_mail_summary(job, state)}\n"
                           f"Log: {job['log']}{retry}\n\nLog tail:\n{_tail(job)}")}
    supplied = job['id'].rsplit('-', 1)[1]
    now = time.time()
    _save(job, state=state, mail='sending', mail_attempt=now, finished=job.get('finished') or now, notice=notice)
    from om_admin_fam_pod import send_to_run
    orca = LocalOrca(timeout=timeout)
    try:
        result = send_to_run(orca, job['run'], notice['subject'], notice['body'],
                             retry_request=str(uuid.UUID(supplied)),
                             require_message_receipt=True, wake=True)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        result = {'code': type(error).__name__}
    if not result.get('message'):
        fallback = _director_fallback_run()
        if fallback and fallback != job['run']:
            try:
                result = send_to_run(orca, fallback, notice['subject'], notice['body'],
                                     retry_request=str(uuid.UUID(supplied)),
                                     require_message_receipt=True, wake=True)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                result = {'code': type(error).__name__}
    if not result.get('message'):
        print('Completion mail unconfirmed: ' + (result.get('code') or 'missing receipt'),
              file=sys.stderr, flush=True)
    _save(job, mail=result.get('message') or 'unconfirmed')
    return 0 if result.get('message') else 1


class LocalOrca:
    def __init__(self, *, timeout=30):
        self.timeout = timeout

    def orca(self, *words, write=False):
        from om_admin_fam_pod import parse_orca

        def run(argv):
            try:
                reply = subprocess.run(core.as_owner(argv), stdin=subprocess.DEVNULL, capture_output=True,
                                       env={**core.env_values(), 'PATH': '/usr/local/bin:/usr/bin'},
                                       timeout=self.timeout, check=False)
                return reply.returncode, reply.stdout, reply.stderr
            except (OSError, subprocess.SubprocessError) as error:
                return 1, b'', str(error).encode()

        result = core.orca_run(run, '/usr/local/bin/orca-ide', (*words, '--environment', 'local'))
        return parse_orca(*result, orchestration=words[:1] == ('orchestration',))


def _atomic_json_write(path: pathlib.Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'.{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp')
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, sort_keys=True, indent=2)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        dir_fd = os.open(str(path.parent), os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def read_blocked_versions(path: pathlib.Path | None = None, *, expected_uid: int = 0) -> dict | None:
    """Read /var/lib/om/release-blocked-versions.json fail-closed. Missing, damaged, foreign-owned or writable => None."""
    import om_auto_install as ai

    path = BLOCKED_VERSIONS_PATH if path is None else pathlib.Path(path)

    try:
        st_info = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st_info.st_mode) or st_info.st_uid != expected_uid or (st_info.st_mode & 0o022):
        return None
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, 'r', encoding='utf-8') as f:
            raw = json.loads(f.read(262144))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(raw, dict):
        return None
    failed, reversed_ = [], []
    for ver, entry in raw.items():
        if (ai.parse_version(ver) is None
                or not isinstance(entry, dict) or entry.get('status') not in _BLOCKED_STATUSES):
            return None
        (reversed_ if entry['status'] == 'reversed' else failed).append(ver)
    return {'failed': tuple(sorted(failed)), 'reversed': tuple(sorted(reversed_)), 'entries': raw}


def ensure_blocked_versions_file(path: pathlib.Path | None = None) -> None:
    """Create an empty blocked-versions file if absent; never overwrite an existing file."""
    path = BLOCKED_VERSIONS_PATH if path is None else pathlib.Path(path)
    try:
        os.lstat(path)
    except FileNotFoundError:
        _atomic_json_write(path, {})


def record_blocked_version(version: str, *, status: str, commit: str = '', reason: str = '',
                           path: pathlib.Path | None = None, expected_uid: int = 0) -> None:
    import om_auto_install as ai

    path = BLOCKED_VERSIONS_PATH if path is None else pathlib.Path(path)

    if status not in _BLOCKED_STATUSES:
        raise ValueError(f'Unknown blocked version status: {status}')
    if ai.parse_version(version) is None:
        raise ValueError(f'Invalid OS version: {version!r}')
    cur = read_blocked_versions(path, expected_uid=expected_uid)
    if cur is None:
        if status == 'reversed' and not path.exists() and not path.is_symlink():
            entries = {}
        else:
            raise ValueError('Blocked versions file is missing, damaged, or untrusted.')
    else:
        entries = dict(cur['entries'])
    if status == 'started' and (entries.get(version) or {}).get('status') == 'reversed':
        raise ValueError(f'Version {version} was reversed; only a hand-started install may free it.')
    entries[version] = {'status': status, 'commit': str(commit)[:40], 'reason': str(reason)[:200], 'at': int(time.time())}
    _atomic_json_write(path, entries)


def settle_blocked_version(version: str, *, succeeded: bool, commit: str = '', reason: str = '',
                           path: pathlib.Path | None = None, expected_uid: int = 0) -> bool:
    import om_auto_install as ai

    path = BLOCKED_VERSIONS_PATH if path is None else pathlib.Path(path)
    if ai.parse_version(version) is None:
        raise ValueError(f'Invalid OS version: {version!r}')
    cur = read_blocked_versions(path, expected_uid=expected_uid)
    if cur is None:
        return False
    entries = dict(cur['entries'])
    existing = (entries.get(version) or {}).get('status')
    if succeeded:
        if existing == 'started':
            entries.pop(version, None)
            _atomic_json_write(path, entries)
    elif existing != 'reversed':
        entries[version] = {'status': 'failed', 'commit': str(commit)[:40], 'reason': str(reason)[:200], 'at': int(time.time())}
        _atomic_json_write(path, entries)
    return True


def reconcile_ordinary_blocked_versions(prior_version: str | None, target_version: str | None, *,
                                        prior_commit: str = '', path: pathlib.Path | None = None,
                                        expected_uid: int = 0) -> str | None:
    """Update blocked-versions ledger after a successful hand-started install. Never raises."""
    try:
        path = BLOCKED_VERSIONS_PATH if path is None else pathlib.Path(path)
        import om_auto_install as ai
        try:
            os.lstat(path)
            existed = True
        except FileNotFoundError:
            existed = False
        created = False
        if not existed:
            created = True
            entries = {}
        else:
            cur = read_blocked_versions(path, expected_uid=expected_uid)
            if cur is None:
                return f'Blocked-versions record {path} is damaged or untrusted; left untouched (automatic installs stay refused).'
            entries = dict(cur['entries'])
        changed = False
        t_key = ai.parse_version(target_version) if isinstance(target_version, str) else None
        p_key = ai.parse_version(prior_version) if isinstance(prior_version, str) else None
        if t_key is not None and target_version in entries:
            entries.pop(target_version, None)
            changed = True
        if t_key is not None and p_key is not None and t_key < p_key:
            entries[prior_version] = {'status': 'reversed', 'commit': str(prior_commit or '')[:40],
                                      'reason': 'returned_to_older_version', 'at': int(time.time())}
            changed = True
        if created or changed:
            _atomic_json_write(path, entries)
        if created:
            return f'Created automatic-install blocked-versions record at {path}.'
        return None
    except (OSError, ValueError, TypeError, ImportError):
        return f'Blocked-versions record {path} could not be updated; left untouched (automatic installs stay refused).'


def record_auto_notice(version: str, code: str, message: str, *, path: pathlib.Path = AUTO_NOTICE_PATH) -> bool:
    """Persist one notice per (version, code). Returns True on first sight, False on repeats."""
    key = f'{version}:{code}'
    raw = {}
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, 'r', encoding='utf-8') as f:
            parsed = json.loads(f.read(262144))
            if isinstance(parsed, dict):
                raw = parsed
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        raw = {}
    if key in raw:
        return False
    raw[key] = {'at': int(time.time()), 'message': str(message)[:240]}
    if len(raw) > 200:
        def _at(k):
            v = raw[k].get('at', 0) if isinstance(raw[k], dict) else 0
            return v if type(v) in (int, float) else 0
        for old_k in sorted(raw, key=_at)[:len(raw) - 200]:
            raw.pop(old_k, None)
    _atomic_json_write(path, raw)
    return True


def collect_unattended_proof(installed_commit: str, target_commit: str, *,
                             repo_dir: pathlib.Path | None = None,
                             timeout: float = IN_LOCK_PROOF_TIMEOUT_S,
                             changed_paths=None, risk_runner=None, proof_reader=None,
                             git_runner=None) -> dict:
    """Run owner-privileged git diff, risk classification, and isolated Pod deep-review proof within one bounded timeout."""
    import om_auto_install_proof as proof_mod
    import om_review_risk as risk_mod

    if not (isinstance(installed_commit, str) and COMMIT.fullmatch(installed_commit)
            and isinstance(target_commit, str) and COMMIT.fullmatch(target_commit)):
        return {'ok': False, 'timed_out': False, 'problems': ('Commits must be full 40-hex SHA1 strings.',)}
    repo = core.HOME / 'dev' / PROJECT if repo_dir is None else pathlib.Path(repo_dir)
    deadline = time.monotonic() + float(timeout)
    mode_protected = set()
    if changed_paths is None:
        rem = deadline - time.monotonic()
        if rem <= 0:
            return {'ok': False, 'timed_out': True, 'problems': ('proof timeout before git diff',)}
        cmd = core.as_owner(['/usr/bin/git', '--no-replace-objects', '-C', str(repo), 'diff', '--raw', '-z',
                             '--no-abbrev', '--no-renames', '--no-relative', '--ignore-submodules=none',
                             installed_commit, target_commit, '--'])
        try:
            cp = (subprocess.run if git_runner is None else git_runner)(
                cmd, cwd='/', env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'},
                stdin=subprocess.DEVNULL, capture_output=True, timeout=rem, check=False)
        except subprocess.TimeoutExpired:
            return {'ok': False, 'timed_out': True, 'problems': ('git diff timed out',)}
        except (OSError, subprocess.SubprocessError):
            return {'ok': False, 'timed_out': False, 'problems': ('git diff failed',)}
        if cp.returncode != 0:
            return {'ok': False, 'timed_out': False, 'problems': ('git diff failed',)}
        if cp.stdout and not cp.stdout.endswith(b'\0'):
            return {'ok': False, 'timed_out': False, 'problems': ('git diff output not NUL-terminated',)}
        parts = os.fsdecode(cp.stdout).split('\0')[:-1] if cp.stdout else []
        if len(parts) % 2:
            return {'ok': False, 'timed_out': False, 'problems': ('git diff output malformed',)}
        parsed_paths = []
        for meta, path in zip(parts[::2], parts[1::2], strict=True):
            fields = meta.split()
            if len(fields) < 5 or not fields[0].startswith(':') or not path:
                return {'ok': False, 'timed_out': False, 'problems': ('git diff metadata malformed',)}
            old_mode, new_mode = fields[0], fields[1]
            parsed_paths.append(path)
            if not (new_mode == '100644' and old_mode in (':000000', ':100644')):
                mode_protected.add(path)
        changed_paths = tuple(parsed_paths)
    else:
        changed_paths = tuple(changed_paths)
    rem = deadline - time.monotonic()
    if rem <= 0:
        return {'ok': False, 'timed_out': True, 'problems': ('proof timeout before risk check',)}
    risk_named = tuple(risk_runner(changed_paths) if risk_runner
                       else (p for p in changed_paths if not risk_mod.is_light(p)))
    protected = tuple(sorted(set(risk_named) | mode_protected))
    program_changed = any(not risk_mod.is_light(p) for p in changed_paths)
    if program_changed and not protected:
        return {'ok': False, 'timed_out': False, 'risk_empty': True,
                'problems': ('Program files changed but om_review_risk named no protected files.',)}
    rem = deadline - time.monotonic()
    if rem <= 0:
        return {'ok': False, 'timed_out': True, 'problems': ('proof timeout before proof reader',)}
    res = (proof_reader(repo, installed_commit, target_commit, protected, timeout=rem)
           if proof_reader else proof_mod.read_deep_review_proof(
               repo, installed_commit, target_commit, protected, timeout=rem))
    if time.monotonic() > deadline:
        return {'ok': False, 'timed_out': True, 'problems': ('in-lock proof exceeded time limit',)}
    if res is None:
        return {'ok': False, 'timed_out': False, 'risk_empty': False, 'protected': protected,
                'changed_blobs': {}, 'reviewed_blobs': {}, 'waived_or_words': {},
                'problems': ('Deep-review proof is missing or unreadable (no proof).',)}
    waived = dict(res.get('waived_or_words') or {})
    covered = dict(res.get('covered') or {})
    changed_blobs = {**covered, **dict(res.get('uncovered') or {})}
    reviewed_blobs = {k: v for k, v in covered.items() if k not in waived}
    return {'ok': True, 'timed_out': False, 'risk_empty': False,
            'protected': protected, 'changed_blobs': changed_blobs,
            'reviewed_blobs': reviewed_blobs, 'waived_or_words': waived,
            'problems': tuple(res.get('problems') or ())}


def check_unattended_lock(*, now=None, store=None) -> tuple[bool, str]:
    """Own lock for unattended installs (store installs_on + normal + not foreign + >= Jan 11), independent of INSTALL_LANE_ENABLED."""
    import math
    import om_admin_store as st

    cur_now = time.time() if now is None else now
    if type(cur_now) not in (int, float) or not math.isfinite(float(cur_now)) or cur_now < st.INSTALLS_ON_EARLIEST:
        return False, 'unattended_before_earliest'
    try:
        s = st.Store() if store is None else store
        if s.foreign():
            return False, 'unattended_store_foreign'
        state = s.state()
    except Exception:
        return False, 'unattended_store_unreadable'
    if not isinstance(state, dict) or state.get('mode') != 'normal':
        return False, 'unattended_stopped'
    if not st.installs_on(state):
        return False, 'unattended_installs_off'
    return True, ''


def _proof_signature(proof) -> tuple | None:
    if not isinstance(proof, dict) or proof.get('ok') is not True:
        return None
    prot = proof.get('protected')
    changed = proof.get('changed_blobs')
    reviewed = proof.get('reviewed_blobs')
    if not (isinstance(prot, (list, tuple)) and isinstance(changed, dict) and isinstance(reviewed, dict)):
        return None
    return (tuple(sorted(str(p) for p in prot)),
            tuple(sorted((str(k), str(v)) for k, v in changed.items())),
            tuple(sorted((str(k), str(v)) for k, v in reviewed.items())))


def _unattended_decide(stage: str, *, installed_version: str, target_version: str,
                       proof: dict, blocked: dict, state: dict, store_foreign: bool,
                       facts: dict | None = None):
    import om_auto_install as ai

    f = facts if isinstance(facts, dict) else {}
    return ai.decide(ai.InstallInputs(
        stage=stage,
        admin_state=state,
        store_foreign=store_foreign,
        hold_active=f.get('hold_active', ai.UNKNOWN),
        cut_origin_verified=f.get('cut_origin_verified', ai.UNKNOWN),
        archive_verified=f.get('archive_verified', ai.UNKNOWN),
        layout_compatible=f.get('layout_compatible', ai.UNKNOWN),
        installed_version=installed_version,
        target_version=target_version,
        failed_versions=blocked['failed'],
        reversed_versions=blocked['reversed'],
        disk_space_ok=f.get('disk_space_ok', ai.UNKNOWN),
        hand_edited_files=f.get('hand_edited_files', ai.UNKNOWN),
        requires_reboot=f.get('requires_reboot', ai.UNKNOWN),
        irreversible_layout_change=f.get('irreversible_layout_change', ai.UNKNOWN),
        requires_spending=f.get('requires_spending', ai.UNKNOWN),
        changes_passwords=f.get('changes_passwords', ai.UNKNOWN),
        risks_data_loss=f.get('risks_data_loss', ai.UNKNOWN),
        changed_files=proof.get('changed_blobs', ai.UNKNOWN) if isinstance(proof, dict) else ai.UNKNOWN,
        protected_files=proof.get('protected', ai.UNKNOWN) if isinstance(proof, dict) else ai.UNKNOWN,
        deep_reviewed_files=proof.get('reviewed_blobs', ai.UNKNOWN) if isinstance(proof, dict) else ai.UNKNOWN,
        install_in_progress=f.get('install_in_progress', ai.UNKNOWN),
        cut_in_progress=f.get('cut_in_progress', ai.UNKNOWN),
        hermes_backup_in_progress=f.get('hermes_backup_in_progress', ai.UNKNOWN),
        maintenance_in_progress=f.get('maintenance_in_progress', ai.UNKNOWN),
        reboot_in_progress=f.get('reboot_in_progress', ai.UNKNOWN),
        recovery_in_progress=f.get('recovery_in_progress', ai.UNKNOWN),
        neighbour_blocker=f.get('neighbour_blocker', ai.UNKNOWN),
        browser_busy=f.get('browser_busy', ai.UNKNOWN),
        hermes_restart_needed=f.get('hermes_restart_needed', ai.UNKNOWN),
    ))


def _first_decision_reason(decision):
    for r in decision.reasons:
        if r.kind == decision.action:
            return r
    return decision.reasons[0] if decision.reasons else None


from om_auto_install import RELEASE_FACT_KEYS, SPECIAL_CHANGE_FACTS  # single source of truth


def _read_regular_file_nofollow(path: pathlib.Path, *, limit: int = 262144) -> bytes | None:
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            return None
        with os.fdopen(fd, 'rb') as f:
            data = f.read(limit + 1)
        return None if len(data) > limit else data
    except OSError:
        try:
            os.close(fd)
        except OSError:
            pass
        return None


def read_release_facts(installed_root: pathlib.Path, target_archive_root: pathlib.Path, *,
                       target_record: dict | None) -> tuple[dict[str, object], tuple[dict, ...]]:
    """Read release-property facts from installed release vs VERIFIED target archive (never a checkout)."""
    import om_auto_install as ai

    all_unknown = {k: ai.UNKNOWN for k in RELEASE_FACT_KEYS}
    if (not isinstance(target_record, dict)
            or target_record.get('origin') != 'github-release'
            or target_record.get('state') != 'verified'):
        return all_unknown, ()
    rec_path = target_record.get('path')
    if not isinstance(rec_path, str) or not rec_path or not os.path.isabs(rec_path):
        return all_unknown, ()
    inst_root, tgt_root = pathlib.Path(installed_root), pathlib.Path(target_archive_root)
    try:
        rec_st = os.lstat(rec_path)
        tgt_st = os.lstat(tgt_root)
        if not (stat.S_ISDIR(rec_st.st_mode) and stat.S_ISDIR(tgt_st.st_mode)):
            return all_unknown, ()
        if os.path.realpath(rec_path) != os.path.realpath(tgt_root):
            return all_unknown, ()
    except OSError:
        return all_unknown, ()

    inst_sc_raw = _read_regular_file_nofollow(inst_root / 'special-changes.json')
    tgt_sc_raw = _read_regular_file_nofollow(tgt_root / 'kit/special-changes.json')
    try:
        inst_entries = ai.parse_special_changes(inst_sc_raw.decode('utf-8')) if inst_sc_raw is not None else None
        tgt_entries = ai.parse_special_changes(tgt_sc_raw.decode('utf-8')) if tgt_sc_raw is not None else None
    except UnicodeDecodeError:
        inst_entries = tgt_entries = None
    sc_facts, new_entries = ai.compare_special_changes(inst_entries, tgt_entries)

    inst_rel = _read_regular_file_nofollow(inst_root / 'lib/om_release.py', limit=1024 * 1024)
    tgt_rel = _read_regular_file_nofollow(tgt_root / 'kit/lib/om_release.py', limit=1024 * 1024)
    inst_layout = ai.parse_install_layout(inst_rel) if inst_rel is not None else None
    tgt_layout = ai.parse_install_layout(tgt_rel) if tgt_rel is not None else None
    layout_ok: object = (inst_layout == tgt_layout) if (inst_layout is not None and tgt_layout is not None) else ai.UNKNOWN
    return {'layout_compatible': layout_ok, **sc_facts}, new_entries


def _extract_release_facts(facts) -> dict:
    import om_auto_install as ai
    src = facts if isinstance(facts, dict) else {}
    return {k: src[k] if type(src.get(k)) is bool else ai.UNKNOWN for k in RELEASE_FACT_KEYS}


def start_unattended(version: str, commit: str, run: str, *, pre_proof: dict,
                     installed_version: str, facts: dict | None = None,
                     now=None, store=None) -> dict:
    """Queue and start a detached unattended OS install job after passing the own lock and pre-lock decision."""
    import om_admin_store as st
    import om_auto_install as ai

    if ai.parse_version(version) is None:
        raise ValueError(f'Invalid OS version: {version!r}')
    if not COMMIT.fullmatch(commit):
        raise ValueError('Supply the full release commit.')
    if not re.fullmatch(r'run_[A-Za-z0-9_-]{1,96}', run):
        raise ValueError('The caller has no verified Orca Run.')
    if os.geteuid() != 0:
        raise ValueError('Run unattended install with root privilege.')
    ok, code = check_unattended_lock(now=now, store=store)
    if not ok:
        return {'ok': False, 'action': 'refuse', 'code': code, 'reason': f'Unattended install locked: {code}.'}
    if _proof_signature(pre_proof) is None:
        return {'ok': False, 'action': 'refuse', 'code': 'proof_unreadable',
                'reason': 'Pre-lock unattended proof is missing or incomplete.'}
    blocked = read_blocked_versions(expected_uid=os.geteuid())
    if blocked is None:
        return {'ok': False, 'action': 'refuse', 'code': 'blocked_versions_unreadable',
                'reason': 'Blocked-versions ledger is missing, damaged, or untrusted.'}
    try:
        s = st.Store() if store is None else store
        state, foreign = s.state(), bool(s.foreign())
    except Exception:
        return {'ok': False, 'action': 'refuse', 'code': 'unattended_store_unreadable',
                'reason': 'Admin store is unreadable.'}
    decision = _unattended_decide(
        'pre_download', installed_version=installed_version, target_version=version,
        proof=pre_proof, blocked=blocked, state=state, store_foreign=foreign, facts=facts)
    if not decision.allow_install:
        first = _first_decision_reason(decision)
        return {'ok': False, 'action': decision.action,
                'code': first.code if first else 'unattended_refused',
                'reason': first.message if first else 'Unattended install refused.'}
    release_facts = {k: bool(facts[k]) for k in RELEASE_FACT_KEYS}
    with _admission('install'):
        if _active('install'):
            return {'ok': False, 'action': 'defer', 'code': 'install_job_active',
                    'reason': 'A detached install job already owns the unit.'}
        stored_proof = {
            'ok': True,
            'protected': list(pre_proof['protected']),
            'changed_blobs': dict(pre_proof['changed_blobs']),
            'reviewed_blobs': dict(pre_proof['reviewed_blobs']),
        }
        return _submit(_queue('install', commit, run, mode='unattended', version=version,
                              pre_proof=stored_proof, release_facts=release_facts))


def verify_unattended_job(commit: str | None, version: str | None, *,
                          job_id: str | None = None, active: str | None = None,
                          cgroup_path: pathlib.Path | None = None,
                          require_version: bool = True) -> dict:
    """Verify this process belongs to the active running unattended release job for this exact commit and version."""
    if os.environ.get('OM_DETACHED_RELEASE') != '1':
        raise ValueError('Unattended install requires a detached release job; hand-typed --unattended is refused.')
    if not os.environ.get('INVOCATION_ID'):
        raise ValueError('Unattended install must run inside its systemd release job unit.')
    cg_file = pathlib.Path('/proc/self/cgroup') if cgroup_path is None else pathlib.Path(cgroup_path)
    try:
        cgroup = cg_file.read_text(encoding='utf-8').strip()
    except OSError:
        raise ValueError('Cannot verify release job unit cgroup for unattended install.') from None
    if not cgroup.endswith('/' + _unit('install')):
        raise ValueError('Unattended install must run inside om-release-install.service.')
    jid = os.environ.get('OM_RELEASE_JOB_ID') if job_id is None else job_id
    if not isinstance(jid, str) or not JOB.fullmatch(jid):
        raise ValueError('Unattended install requires a valid release job id.')
    active_id = _active('install') if active is None else active
    if active_id != jid:
        raise ValueError('Unattended install job is not the active systemd release job.')
    job = _read(_record('install', jid))
    if (not isinstance(job, dict) or job.get('id') != jid
            or job.get('state') != 'running' or job.get('mode') != 'unattended'
            or not commit or job.get('commit') != commit
            or (require_version and (not version or job.get('version') != version))):
        raise ValueError('Unattended install job record does not match the running unattended commit and version.')
    return job


def verify_unattended_in_lock(job: dict, *, installed_version: str, target_version: str,
                              target_commit: str, in_proof: dict, facts: dict | None = None,
                              now=None, store=None) -> None:
    """Re-verify own lock, pre-lock vs in-lock proof, and pure decision under the release lock, then mark started."""
    import om_admin_store as st

    ok, code = check_unattended_lock(now=now, store=store)
    if not ok:
        raise ValueError(f'Unattended install locked in lock: {code}.')
    pre_sig = _proof_signature(job.get('pre_proof'))
    in_sig = _proof_signature(in_proof)
    if pre_sig is None or in_sig is None or pre_sig != in_sig:
        raise ValueError('Unattended release proof missing or changed between pre-lock and in-lock checks.')
    blocked = read_blocked_versions(expected_uid=os.geteuid())
    if blocked is None:
        raise ValueError('Blocked-versions ledger is missing, damaged, or untrusted.')
    try:
        s = st.Store() if store is None else store
        state, foreign = s.state(), bool(s.foreign())
    except Exception:
        raise ValueError('Unattended install locked in lock: unattended_store_unreadable.') from None
    decision = _unattended_decide(
        'in_lock', installed_version=installed_version, target_version=target_version,
        proof=in_proof, blocked=blocked, state=state, store_foreign=foreign, facts=facts)
    if not decision.allow_install:
        first = _first_decision_reason(decision)
        raise ValueError(f"Unattended install refused in lock ({first.code if first else 'refused'}).")
    record_blocked_version(
        target_version, status='started', commit=target_commit,
        reason='unattended_started', expected_uid=os.geteuid())


if __name__ == '__main__':
    action, kind, ident, run = sys.argv[1:]
    if kind != 'install' or os.geteuid() != 0:
        sys.exit('Wrong privilege for the release job.')
    cgroup = pathlib.Path('/proc/self/cgroup').read_text().strip()
    if not os.environ.get('INVOCATION_ID') or not cgroup.endswith('/' + _unit(kind)):
        sys.exit('Start the release job through its systemd unit.')
    job = _read(_record(kind, ident))
    if job['run'] != run:
        sys.exit('The job Run differs from the admitted Run.')
    fd = os.open(_record(kind, ident).with_suffix('.log'), os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
    try:
        os.dup2(fd, 1)
        os.dup2(fd, 2)
    finally:
        os.close(fd)
    sys.exit({'run': _run, 'finish': _finish}[action](job))
