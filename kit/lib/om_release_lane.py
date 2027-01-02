"""Dev kit acceptance and exact-prior recovery. Dormant until explicitly enabled.

The journal is intent-before-effect. An exchange always leaves a complete kit at
INSTALLED; after an interruption the two manifest identities determine which side
of the exchange ran. Recovery only moves forward to the recorded prior.
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import stat
import subprocess
import sys
import time

# -I excludes the script directory. Recovery uses this retained kit's library,
# even when the exact prior at INSTALLED predates the lane command entirely.
if __name__ == '__main__':
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

_SETTINGS_ERROR = None
if __name__ == '__main__':
    try:
        from om_core import (BINDIR, INSTALLED, MANIFEST_FILE, RELEASE_FILE, ROLLBACK, VAR,
                             atomic, fsync_directory, iso_now, os_version_key)
    except Exception as _core_exc:
        try:
            import om_settings as _om_settings
            _is_settings_err = isinstance(_core_exc, _om_settings.SettingsError)
        except Exception:
            _is_settings_err = False
        if not _is_settings_err:
            raise
        _SETTINGS_ERROR = str(_core_exc) or 'settings_unreadable'
        BINDIR = pathlib.Path('/usr/local/bin')
        INSTALLED = pathlib.Path('/usr/local/lib/om')
        MANIFEST_FILE = 'source-manifest.json'
        RELEASE_FILE = 'release.json'
        ROLLBACK = pathlib.Path('/var/lib/om/rollback')
        VAR = pathlib.Path('/var/lib/om')
        atomic = fsync_directory = iso_now = os_version_key = None
else:
    from om_core import (BINDIR, INSTALLED, MANIFEST_FILE, RELEASE_FILE, ROLLBACK, VAR,
                         atomic, fsync_directory, iso_now, os_version_key)

INSTALL_LANE_ENABLED = False
AUTO_RETURN_ENABLED = False
BOOT_RESUME_ENABLED = False
POD_PLACE_ENABLED = False
POD_WAIT_REPORT_SECONDS = 300
POD_STATUS_WAITING_PLACE = 'Pod not placed yet'
POD_STATUS_WAITING_RESTORE = 'OS is back, Pod not yet'
POD_RETRY_NEXT_TRY = 'retry via om_release_lane.resume_pod() / recurring root timer once active Pod callers exit'
POD_STATES = frozenset(('snapshot_taken', 'placed', 'waiting_place', 'waiting_restore', 'unfinished', 'restored', 'failed'))
POD_PHASES = frozenset(('snapshot', 'place', 'restore', 'done'))
PRIOR_RECOVER_PROTOCOL = 2
RECORD = VAR / 'release-lane.json'
MAX_RECORD_BYTES = 65536
MAX_DETAIL = 160
MAX_UNITS = 128
UNIT_OBSERVATION_TIMEOUT = 10
# Fixed, closed delay exceeds the kit units' largest RestartSec (15 seconds).
UNIT_SETTLE_SECONDS = 16
ROOT_UID = 0
SETTLED = frozenset(('COMPLETE', 'FAILED_RESTORED', 'FAILED', 'HOLD'))
HEX = re.compile(r'[0-9a-f]{64}\Z')
COMMIT = re.compile(r'[0-9a-f]{40}\Z')
IDENTIFIER = re.compile(r'[A-Za-z0-9_.:@/\\-]{1,160}\Z')
UNIT = re.compile(r'[A-Za-z0-9_.:@\\-]+\.(?:service|scope|timer|mount|automount|socket|target|path|swap|slice)\Z')


class Unreadable(ValueError):
    """An observation did not establish a verdict; never a definite failure."""


class LaneHold(ValueError):
    """PREPARE/binding refused the forward transaction, with a durable reason."""


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def _json(raw):
    return json.dumps(raw, sort_keys=True, separators=(',', ':')).encode()


_fsync_dir = fsync_directory


def save(record):
    # No probe output, exception text or environment is accepted by this writer.
    # Producers below construct this closed schema from identities and short codes.
    record['updated_at'] = iso_now().isoformat()
    raw = _json(record) + b'\n'
    if len(raw) > MAX_RECORD_BYTES:
        raise Unreadable('lane_record_bound')
    atomic(RECORD, raw.decode(), 0o600)
    _fsync_dir(RECORD.parent)


def _read_record(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != ROOT_UID or stat.S_IMODE(info.st_mode) != 0o600:
            raise Unreadable('unsafe_lane_record')
        raw = stream.read(MAX_RECORD_BYTES + 1)
        if len(raw) > MAX_RECORD_BYTES:
            raise Unreadable('lane_record_bound')
    record = json.loads(raw)
    tx_id = record.get('transaction_id') if isinstance(record, dict) else None
    if not isinstance(record, dict) or record.get('schema') != 1 or not isinstance(tx_id, str) or not re.fullmatch(r'[0-9a-f]{32}', tx_id):
        raise Unreadable('invalid_lane_record')
    if record.get('status') not in SETTLED | {'PREPARE', 'FORWARD', 'ACCEPT', 'RESTORE'}:
        raise Unreadable('invalid_lane_record')
    highest = record.get('highest_attempted_version')
    if highest is not None and (not isinstance(highest, str) or len(highest) > 80 or not re.fullmatch(r'[A-Za-z0-9.+_-]+', highest)):
        raise Unreadable('invalid_lane_record')
    if 'interrupted' in record and not isinstance(record['interrupted'], bool):
        raise Unreadable('invalid_lane_record')
    if 'boot_resume_attempts' in record:
        attempts = record['boot_resume_attempts']
        if not isinstance(attempts, int) or isinstance(attempts, bool) or not (0 <= attempts <= 10):
            raise Unreadable('invalid_lane_record')
    if record.get('reason') is not None and not isinstance(record['reason'], str):
        raise Unreadable('invalid_lane_record')
    pod = record.get('pod')
    if pod is not None:
        if (not isinstance(pod, dict) or pod.get('state') not in POD_STATES or pod.get('phase') not in POD_PHASES
                or (pod.get('attempt_id') is not None and (not isinstance(pod['attempt_id'], str) or not re.fullmatch(r'[0-9a-f]{32}', pod['attempt_id'])))
                or (pod.get('in_flight_attempt_id') is not None and (not isinstance(pod['in_flight_attempt_id'], str) or not re.fullmatch(r'[0-9a-f]{32}', pod['in_flight_attempt_id'])))
                or (pod.get('snapshot_path') is not None and not isinstance(pod['snapshot_path'], str))):
            raise Unreadable('invalid_lane_record')
    return record


def read_record(path=None):
    """Explicit three-way read of the plain JSON lane record: good / missing / unreadable."""
    target = RECORD if path is None else pathlib.Path(path)
    try:
        return 'good', _read_record(target)
    except FileNotFoundError:
        return 'missing', None
    except (OSError, ValueError, TypeError, AttributeError, RecursionError) as error:
        return 'unreadable', str(error) or type(error).__name__


def load():
    state, data = read_record()
    return data if state == 'good' else None


def _leftover_old_dirs(parent=None) -> list[str]:
    root = INSTALLED.parent if parent is None else pathlib.Path(parent)
    try:
        with os.scandir(root) as entries:
            return sorted(e.name for e in entries if e.name.startswith('.om-old-'))
    except FileNotFoundError:
        return []


def _max_version(left: str | None, right: str | None) -> str | None:
    if not left:
        return right
    if not right:
        return left
    lk, rk = os_version_key(left), os_version_key(right)
    if lk and rk:
        return right if rk >= lk else left
    return right if right >= left else left


def highest_attempted() -> str | None:
    """Return the highest version ever attempted across RECORD and archived lane records."""
    state, data = read_record()
    if state == 'unreadable':
        raise LaneHold('previous_lane_unsettled')
    best = data.get('highest_attempted_version') if state == 'good' else None
    try:
        with os.scandir(ROLLBACK) as entries:
            archives = sorted(
                pathlib.Path(e.path) for e in entries
                if re.fullmatch(r'release-lane-[0-9a-f]{32}\.json', e.name)
            )
    except FileNotFoundError:
        archives = []
    for path in archives:
        try:
            rec = _read_record(path)
        except (OSError, ValueError, TypeError, AttributeError, RecursionError):
            raise LaneHold('previous_lane_unsettled') from None
        if path.name != 'release-lane-' + rec['transaction_id'] + '.json':
            raise LaneHold('previous_lane_unsettled')
        best = _max_version(best, rec.get('highest_attempted_version'))
    return best


def version_blocked(candidate_version: str) -> bool:
    """True when an automatic retry would re-attempt a version <= highest_attempted_version."""
    best = highest_attempted()
    if not best or not candidate_version:
        return False
    ck, bk = os_version_key(candidate_version), os_version_key(best)
    if ck and bk:
        return ck <= bk
    return candidate_version <= best


def rollback_dependencies(base):
    """Keep exact journal references, including archived recovery records."""
    with os.scandir(base) as entries:
        archives = sorted(pathlib.Path(e.path) for e in entries if e.name.startswith('release-lane-'))
    protected = set()
    for path in (RECORD, *archives):
        try:
            record = _read_record(path)
        except FileNotFoundError:
            if path == RECORD:
                continue
            raise
        if path != RECORD and path.name != 'release-lane-' + record['transaction_id'] + '.json':
            raise Unreadable('unresolved_lane_archive')
        pod = record.get('pod')
        if isinstance(pod, dict) and pod.get('snapshot_path') is not None:
            pod_snap = pathlib.Path(pod['snapshot_path'])
            if pod_snap.parent != base or pod_snap.name != 'pod-' + record['transaction_id']:
                raise Unreadable('unresolved_lane_pod_snapshot')
            protected.add(str(pod_snap))
        snapshot, restore = record.get('snapshot'), record.get('restore')
        if snapshot is None and restore is None and (
                (record['status'] == 'COMPLETE' and record.get('restorable') is False)
                or (record['status'] == 'HOLD' and (
                    record.get('reason') == 'stopped_before_exchange'
                    or record.get('restorable') is False
                    or (record.get('interrupted') is True and record.get('restorable') is not True)))):
            continue
        if not isinstance(snapshot, str) or snapshot != str(_snapshot(record, base=base)):
            raise Unreadable('unresolved_lane_snapshot')
        if restore is not None or record['status'] == 'RESTORE':
            if (not isinstance(restore, dict)
                    or restore.get('snapshot_path') != snapshot
                    or restore.get('failed_path') != snapshot
                    or restore.get('runner_path') not in (snapshot, str(INSTALLED))):
                raise Unreadable('unresolved_lane_restore')
        protected.add(snapshot)
    return protected


def _protected(path):
    info = path.lstat()
    if info.st_uid != ROOT_UID or info.st_mode & 0o022 or stat.S_ISLNK(info.st_mode):
        raise Unreadable('unsafe_kit')
    return info


def claimed_identity(root):
    """Read identity only; damaged candidate source is an acceptance failure."""
    root = pathlib.Path(root)
    for path in (root, root / MANIFEST_FILE, root / RELEASE_FILE, root / 'VERSION'):
        _protected(path)
    raw, release = (root / MANIFEST_FILE).read_bytes(), (root / RELEASE_FILE).read_bytes()
    data = json.loads(release)
    if not isinstance(data, dict):
        raise Unreadable('release_shape')
    version, commit = data.get('version'), data.get('source_commit')
    if not isinstance(version, str) or len(version) > 80 or not re.fullmatch(r'[A-Za-z0-9.+_-]+', version):
        raise Unreadable('version_unknown')
    if not isinstance(commit, str) or not COMMIT.fullmatch(commit) or (root / 'VERSION').read_text().strip() != version:
        raise Unreadable('commit_unknown')
    return {'version': version, 'commit': commit, 'manifest_sha256': digest(raw),
            'release_sha256': digest(release)}


def identity(root):
    """Verify source against its own manifest, independently of managed /etc."""
    import om_install
    root = pathlib.Path(root)
    if not stat.S_ISDIR(_protected(root).st_mode):
        raise Unreadable('missing_kit')
    _protected(root / MANIFEST_FILE)
    try:
        expected = om_install.verify_kit_manifest(root)
    except ValueError as error:
        raise Unreadable('manifest_invalid:' + str(error)[:80]) from None
    if len(expected) > 8192:
        raise Unreadable('manifest_shape')
    for current, dirs, _files in os.walk(root, onerror=om_install._raise_walk_error, followlinks=False):
        dirs[:] = [d for d in dirs if d != '__pycache__']
        _protected(pathlib.Path(current))
    for rel, sha in expected.items():
        if not HEX.fullmatch(str(sha)):
            raise Unreadable('manifest_entry')
        _protected(root / rel)
    return claimed_identity(root)


def prior_supports_recover(root) -> bool:
    """True when the retained kit carries the A4 prior-copy recover entry point."""
    script = pathlib.Path(root) / 'lib/om_release_lane.py'
    try:
        _protected(script)
        return b'PRIOR_RECOVER_PROTOCOL = 2' in script.read_bytes()
    except (OSError, ValueError):
        return False


def _check(status, reason):
    return {'status': status, 'detail': reason[:MAX_DETAIL]}


def _default_command_check():
    for sub in (('help',), ('help', 'host', 'update', 'apply', '--json')):
        try:
            done = subprocess.run(
                [sys.executable, '-I', str(INSTALLED / 'bin/omctl'), *sub],
                capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL,
            )
        except (OSError, subprocess.SubprocessError):
            return 'unknown', 'command_startup_unreadable'
        if done.returncode != 0:
            return 'fail', 'command_startup_failed'
    return 'pass', 'command_ok'


def seat_admission_check(tx):
    """Evaluate manual apply's recorded _check_release_seats answer: pass / fail / unknown."""
    seat_info = getattr(tx, 'seat_admission', None)
    if not isinstance(seat_info, dict) or seat_info.get('inventory_complete') is not True or not isinstance(seat_info.get('seats'), list):
        return 'unknown', 'seat_admission_unavailable'
    for row in seat_info['seats']:
        if not isinstance(row, dict) or type(row.get('passed')) is not bool:
            return 'unknown', 'seat_admission_unavailable'
        if not row['passed']:
            return 'fail', 'seat_admission_failed:' + str(row.get('seat') or 'unknown')
    return 'pass', 'seat_admission_ok'


def _default_admission_check():
    try:
        from om_owner_requests import SOCKET
        from om_telegram_relay import exchange
        result = exchange(SOCKET, {'v': 1, 'op': 'operation.capabilities'}, timeout=30)
    except ValueError:
        return 'unknown', 'capabilities_admission_unreadable'
    except OSError:
        return 'fail', 'capabilities_admission_failed'
    except Exception:
        return 'unknown', 'capabilities_admission_unreadable'
    if isinstance(result, dict) and result.get('ok') is True and isinstance(result.get('capabilities'), list):
        return 'pass', 'capabilities_admission_ok'
    return 'fail', 'capabilities_admission_failed'


def _unit_state_and_result(unit):
    """One bounded read of Type, ActiveState, SubState, Result, NRestarts and start timestamp."""
    props = ('Type', 'ActiveState', 'SubState', 'Result', 'NRestarts', 'ExecMainStartTimestampMonotonic')
    try:
        done = subprocess.run(['systemctl', 'show', '--property=' + ','.join(props), unit],
                              capture_output=True, text=True, timeout=UNIT_OBSERVATION_TIMEOUT, stdin=subprocess.DEVNULL)
        rows = [line.split('=', 1) for line in done.stdout.splitlines() if '=' in line]
        vals = dict(rows)
        if done.returncode or len(done.stdout) > 512 or len(rows) != len(props) or set(vals) != set(props):
            raise ValueError('unit_state_unreadable')
        if any(not re.fullmatch(r'[0-9]{1,20}', vals[k]) for k in props[4:]):
            raise ValueError('unit_state_unreadable')
        return (vals['Type'], vals['ActiveState'], vals['SubState'], vals['Result'], int(vals[props[4]]), int(vals[props[5]]))
    except Exception:
        raise Unreadable('unit_state_unreadable') from None


def _check_services(record, tx):
    """Check only touched kit-backed units after one settle delay; name newly failed unrelated units."""
    unrelated_failed, before_states = [], (record.get('unit_baseline') or {}).get('states')
    try:
        inventory = _kit_backed_units()
        touched = sorted(_restarted_kit_units(tx, inventory)) if tx is not None else []
        loaded = _loaded_unit_names()
        first = {u: _unit_state_and_result(u) for u in touched}
    except Exception:
        return _check('unknown', 'unit_state_unreadable'), unrelated_failed
    if touched:
        time.sleep(UNIT_SETTLE_SECONDS)
    unknown_reason, fail_reason = None, None
    for unit in touched:
        try:
            utype, state, sub, res, restarts, started = _unit_state_and_result(unit)
        except Exception:
            unknown_reason = unknown_reason or ('unit_state_unreadable:' + unit)
            continue
        if state in ('activating', 'reloading', 'deactivating'):
            unknown_reason = unknown_reason or f'unit_{state}:{unit}'
        elif utype == 'oneshot':
            if state == 'failed' or (state == 'inactive' and res != 'success'):
                fail_reason = fail_reason or ('affected_service_failed:' + unit)
            elif state not in ('active', 'inactive'):
                unknown_reason = unknown_reason or ('unit_state_unreadable:' + unit)
        else:
            if state != 'active' or sub != 'running':
                fail_reason = fail_reason or ('affected_service_failed:' + unit)
            elif first[unit][1:3] == ('active', 'running') and (restarts, started) != first[unit][4:6]:
                fail_reason = fail_reason or ('affected_service_restarted:' + unit)
    if isinstance(before_states, dict):
        for unit in sorted(set(before_states) & loaded):
            if unit not in touched and before_states.get(unit) != 'failed':
                try:
                    if _active_state(unit) == 'failed':
                        unrelated_failed.append(unit)
                except Exception:
                    pass
    if unknown_reason:
        return _check('unknown', unknown_reason), unrelated_failed
    if fail_reason:
        return _check('fail', fail_reason), unrelated_failed
    return _check('pass', 'services_ok'), unrelated_failed


def verdict(record, *, tx=None, child_exit=None, check_command=None, check_admission=None):
    """Single post-exchange verdict across the definite-failure classes."""
    checks = {}
    if child_exit is not None and child_exit != 0:
        checks['child'] = _check('fail', f'child_exit_{child_exit}')
    else:
        checks['child'] = _check('pass', 'child_ok')

    expected = record.get('candidate')
    try:
        actual = claimed_identity(INSTALLED)
        if expected is not None and actual != expected:
            checks['identity'] = _check('fail', 'candidate_identity_mismatch')
        else:
            checks['identity'] = _check('pass', 'identity_ok')
    except Unreadable:
        checks['identity'] = _check('fail', 'candidate_identity_invalid')
    except Exception:
        checks['identity'] = _check('unknown', 'identity_unreadable')

    try:
        import om_kit
        failures, partial = om_kit.integrity(INSTALLED)
        checks['integrity'] = _check('unknown' if partial else 'fail' if failures else 'pass',
                                     'integrity_partial' if partial else 'installed_integrity' if failures else 'integrity_ok')
    except Exception:
        checks['integrity'] = _check('unknown', 'integrity_unreadable')

    for name, fn in (('command', check_command or _default_command_check),
                     ('admission', check_admission or _default_admission_check)):
        try:
            st, detail = fn()
            checks[name] = _check(st if st in ('pass', 'fail', 'unknown') else 'unknown', detail)
        except Exception:
            checks[name] = _check('unknown', name + '_unreadable')

    checks['services'], unrelated_failed = _check_services(record, tx)

    unknown = next((c['detail'] for c in checks.values() if c['status'] == 'unknown'), None)
    if unknown is not None:
        return {'outcome': 'unknown', 'reason': unknown, 'checks': checks, 'unrelated_failed_units': unrelated_failed}
    failed = next((c['detail'] for c in checks.values() if c['status'] == 'fail'), None)
    if failed is not None:
        return {'outcome': 'fail', 'reason': failed, 'checks': checks, 'unrelated_failed_units': unrelated_failed}
    return {'outcome': 'pass', 'reason': '', 'checks': checks, 'unrelated_failed_units': unrelated_failed}


def verify_installed(tx, *, record=None, check_command=None, check_admission=None):
    """Run the unified verdict for manual `host update apply` without triggering auto-return."""
    rec = record if record is not None else {'candidate': None, 'unit_baseline': None}
    return verdict(rec, tx=tx, check_command=check_command, check_admission=check_admission)


def _finish(record, status, reason):
    record.update(status=status, reason=reason[:MAX_DETAIL], completed_at=iso_now().isoformat())
    save(record)
    if status in ('FAILED_RESTORED', 'FAILED'):
        cand = record.get('candidate') if isinstance(record, dict) else None
        ver = cand.get('version') if isinstance(cand, dict) else None
        commit = (cand.get('commit') or '') if isinstance(cand, dict) else ''
        if isinstance(ver, str) and ver:
            try:
                import om_release_jobs as rj
                if rj.BLOCKED_VERSIONS_PATH.parent.exists() and os.access(rj.BLOCKED_VERSIONS_PATH.parent, os.W_OK):
                    rj.settle_blocked_version(
                        ver, succeeded=False, commit=commit,
                        reason='lane_return' if status == 'FAILED_RESTORED' else 'lane_failed',
                        path=rj.BLOCKED_VERSIONS_PATH, expected_uid=ROOT_UID)
            except (ImportError, AttributeError, ValueError, OSError, TypeError):
                pass
    return _result(record, reason)


def _recovery_command(runner_kit, transaction_id):
    return ('sudo python3 -I ' + str(pathlib.Path(runner_kit) / 'lib/om_release_lane.py')
            + ' recover --transaction ' + transaction_id)


def _expected_runner_path(record, step=None):
    restore_info = record.get('restore') or {}
    if step == 'restored_unaccepted':
        return restore_info.get('installed_path') or str(INSTALLED)
    return restore_info.get('runner_path')


def _effective_recovery_command(record):
    """Return the recovery command for the current side of the exchange, even before handoff checkpoint."""
    restore_info = record.get('restore') if isinstance(record, dict) else None
    if not isinstance(restore_info, dict):
        return None
    if record.get('status') == 'HOLD':
        return None
    if record.get('status') == 'RESTORE':
        try:
            if recovery_step(record) == 'restored_unaccepted':
                return _recovery_command(_expected_runner_path(record, 'restored_unaccepted'), record['transaction_id'])
        except Exception:
            pass
    return restore_info.get('recovery_command')


def _retarget_sys_path(old_lib, new_lib):
    old_str, new_str = str(old_lib), str(new_lib)
    sys.path[:] = [new_str if entry == old_str else entry for entry in sys.path]


def _result(record=None, code='', recovery=None, recovery_command=None, *, omit_recovery_command=False):
    is_hold = isinstance(record, dict) and record.get('status') == 'HOLD'
    cmd = None if (omit_recovery_command or is_hold) else (
        recovery_command if recovery_command is not None else _effective_recovery_command(record)
    )
    return {'schema': 1, 'transaction_id': record.get('transaction_id') if record else None,
            'status': record.get('status') if record else 'HOLD', 'code': code,
            'reason': record.get('reason', '') if record else code,
            'recovery': recovery, 'record': record,
            'recovery_command': cmd}


def settle_hold(record, reason):
    """Settle an unsettled PREPARE/FORWARD/ACCEPT record to HOLD without touching RESTORE or settled records."""
    if not isinstance(record, dict) or record.get('status') in SETTLED | {'RESTORE'}:
        return _result(record)
    return _finish(record, 'HOLD', reason)


def _hold(record, reason):
    _finish(record, 'HOLD', reason)
    raise LaneHold(reason)


HOLD_CLEAR_GUIDE = ('For a settled readable HOLD: fix the cause (or restore from rollback/kit-* and remove '
                    'any verified .om-old-* leftover), then re-run sudo omctl host update apply '
                    '(re-runs the verdict on the installed candidate with no second exchange).')
UNREADABLE_CLEAR_GUIDE = ('Follow the manual journal procedure in docs/run/MAINTAIN.md (check regular-file '
                          'type, integrity and root:root 0600 permissions with sudo stat) before moving aside '
                          'with sudo mv --no-clobber /var/lib/om/release-lane.json '
                          '/var/lib/om/rollback/release-lane-unreadable-$(date -u +%Y%m%dT%H%M%SZ).json.')


def _other_install_job_active() -> bool:
    try:
        import om_release_jobs as jobs
        active = jobs._active('install')
        return bool(active and active != os.environ.get('OM_RELEASE_JOB_ID'))
    except Exception:
        return True


def _archive_previous():
    state, previous = read_record()
    if state == 'missing':
        return None
    if state == 'unreadable':
        raise LaneHold('previous_lane_unsettled')
    if _pod_pending(previous):
        raise LaneHold('pod_placement_pending')
    if previous['status'] in ('PREPARE', 'FORWARD', 'ACCEPT'):
        try:
            _transaction(previous)
            why = None if _other_install_job_active() else 'interrupted_' + previous['status'].lower()
        except Exception:
            why = 'transaction_unknown'
        if why:
            previous['interrupted'] = True
            _finish(previous, 'HOLD', why)
    if previous['status'] not in SETTLED:
        raise LaneHold('previous_lane_unsettled')
    archive = ROLLBACK / ('release-lane-' + previous['transaction_id'] + '.json')
    archive.parent.mkdir(parents=True, exist_ok=True)
    if archive.exists():
        if archive.read_bytes() != RECORD.read_bytes():
            raise LaneHold('previous_lane_unsettled')
    else:
        os.link(RECORD, archive, follow_symlinks=False)
        _fsync_dir(archive.parent)
    return previous.get('highest_attempted_version')


def check_previous():
    # Run before a new release record replaces the previous transaction's status.
    if INSTALL_LANE_ENABLED:
        _archive_previous()


def reconcile_interrupted(notify=None):
    """Detect an interrupted or unreadable record or leftover .om-old-* copy; hold and notify.

    Call only under exclusive lock after confirming no apply or accept transaction is running.
    """
    state, data = read_record()
    report = None
    if state == 'unreadable':
        report = {'status': 'HOLD', 'interrupted': True, 'reason': f'record_unreadable: {data}',
                  'hold_clear': UNREADABLE_CLEAR_GUIDE}
    elif state == 'good' and _pod_pending(data):
        report = {**data, 'pod_status': pod_status(data),
                  **({'recovery_command': _effective_recovery_command(data)} if data['status'] == 'RESTORE' else {})}
    elif state == 'good' and data['status'] in ('PREPARE', 'FORWARD', 'ACCEPT'):
        prior_phase = data['status'].lower()
        updated = {**data, 'interrupted': True}
        try:
            _finish(updated, 'HOLD', 'interrupted_' + prior_phase)
            report = updated
        except (Unreadable, OSError) as error:
            report = {'status': 'HOLD', 'interrupted': True,
                      'reason': f'interrupted_{prior_phase}_unsaved: {error}',
                      'hold_clear': UNREADABLE_CLEAR_GUIDE}
    elif state == 'good' and data['status'] == 'RESTORE':
        report = {**data, 'recovery_command': _effective_recovery_command(data),
                  **({'pod_status': pod_status(data)} if isinstance(data.get('pod'), dict) else {})}
    elif state == 'good' and (data['status'] == 'HOLD' or data.get('interrupted')):
        report = data
    elif left := _leftover_old_dirs(INSTALLED.parent):
        report = {'status': 'HOLD', 'interrupted': False,
                  'reason': 'leftover_old_copy: ' + ', '.join(left[:4]),
                  'leftover': left, 'hold_clear': HOLD_CLEAR_GUIDE}
    if report is not None and notify is not None:
        notify(report)
    return report


def record_candidate(prepared, stage):
    """Record the exact staged manifest identity on disk directly before exchange."""
    record, _before = prepared
    record['candidate'] = claimed_identity(stage)
    save(record)


def abort_before_exchange(prepared, prev_highest):
    """Settle a prepared record when Stop fires before exchange without counting the version."""
    record, _before = prepared
    record['highest_attempted_version'] = prev_highest
    try:
        _finish(record, 'HOLD', 'stopped_before_exchange')
    except Unreadable as error:
        if str(error) != 'lane_record_bound':
            raise
        record.pop('unit_baseline', None)
        _finish(record, 'HOLD', 'stopped_before_exchange')


def prepare(tx, *, candidate=None):
    """Called only under today's apply lock, before any forward source effect."""
    if not INSTALL_LANE_ENABLED:
        raise LaneHold('lane_disabled')
    prev_highest = _max_version(_archive_previous(), highest_attempted())
    left = _leftover_old_dirs(INSTALLED.parent)
    if left:
        raise LaneHold('leftover_old_copy: ' + ', '.join(left[:4]))
    record = {'schema': 1, 'transaction_id': tx.id, 'status': 'PREPARE', 'phase': 'PREPARE',
              'owner_job_id': os.environ.get('OM_RELEASE_JOB_ID') or None,
              'prior': None, 'candidate': None, 'highest_attempted_version': prev_highest,
              'interrupted': False, 'snapshot': None, 'prior_runner_sha256': None,
              'prior_recover_capable': False, 'checks': {}, 'reason': '', 'restore': None}
    try:
        record['unit_baseline'] = _prepare_units()
    except Unreadable as error:
        _hold(record, str(error))
    try:
        record['prior'] = identity(INSTALLED)
    except (OSError, ValueError, TypeError, KeyError):
        _hold(record, 'prior_snapshot_unverifiable')
    runner = INSTALLED / 'lib/om_release_lane.py'
    if runner.is_file():
        try:
            _protected(runner)
            record['prior_runner_sha256'] = digest(runner.read_bytes())
            record['prior_recover_capable'] = prior_supports_recover(INSTALLED)
        except (OSError, ValueError):
            record['prior_runner_sha256'] = None
            record['prior_recover_capable'] = False
    if candidate is not None:
        try:
            record['candidate'] = identity(candidate)
        except (OSError, ValueError, TypeError, KeyError):
            _hold(record, 'candidate_unverifiable')
    cand_ver = (record['candidate'] or {}).get('version') or tx.to_version
    record['highest_attempted_version'] = _max_version(prev_highest, cand_ver)
    try:
        # Capture names, not mtimes: only a path created by this promotion may bind.
        before = {str(p) for p in ROLLBACK.glob('kit-*')}
    except OSError:
        _hold(record, 'prior_snapshot_missing')
    record.update(status='FORWARD', phase='FORWARD')
    try:
        save(record)
    except Unreadable as error:
        if str(error) != 'lane_record_bound':
            raise
        record.pop('unit_baseline', None)
        _hold(record, 'lane_record_bound')
    return record, before


def bind(prepared):
    record, before = prepared
    try:
        record['candidate'] = identity(INSTALLED)
    except Exception:
        _hold(record, 'candidate_unverifiable')
    try:
        paths = [p for p in ROLLBACK.glob('kit-*') if str(p) not in before]
        if not paths:
            record.update(snapshot=None, restorable=False, reason='no_retained_prior',
                          snapshot_reason='no_retained_prior')
            save(record)
            return
        if len(paths) != 1 or identity(paths[0]) != record['prior']:
            raise Unreadable('prior_mismatch')
        record.update(snapshot=str(paths[0]), restorable=True,
                      snapshot_manifest_sha256=record['prior']['manifest_sha256'])
    except Exception:
        _hold(record, 'prior_snapshot_missing')
    save(record)


def _snapshot(record, *, base=None):
    base = ROLLBACK if base is None else base
    path = pathlib.Path(record['snapshot'])
    if path.parent != base or not re.fullmatch(r'kit-[0-9]+', path.name):
        raise Unreadable('snapshot_path')
    return path


def _transaction(record):
    import om_release
    tx = om_release.Transaction.load()
    if tx is None or tx.id != record['transaction_id'] or tx.role != 'dev' or tx.status != 'complete':
        raise Unreadable('transaction_unknown')
    return tx


def _kit_backed_units():
    import om_release
    # The plan uses the installer's own document renderers and unit inventory.
    # No unit-name list is copied here. A new rendered unit is covered automatically.
    documents = om_release.generated_documents('dev')
    units = set()
    for path, text in documents.items():
        path = pathlib.PurePosixPath(path)
        if path.parent != pathlib.PurePosixPath('/etc/systemd/system'):
            continue
        if any(line.lstrip().startswith('Exec') and str(INSTALLED) in line
               for line in text.replace('\\\n', '').splitlines()):
            units.add(path.name)
    return units


def _unit_name_valid(unit, *, template=False):
    if not isinstance(unit, str) or len(unit) > 255 or unit.startswith('-') or not UNIT.fullmatch(unit):
        return False
    stem = unit.rsplit('.', 1)[0]
    if not stem or stem.count('@') > 1 or stem.startswith('@') or (stem.endswith('@') and not template):
        return False
    # Backslashes are systemd's hex escapes, never arbitrary shell-style escapes.
    return re.fullmatch(r'(?:[A-Za-z0-9_.:@-]|\\x[0-9a-fA-F]{2})+', unit) is not None


def _in_inventory(unit, inventory):
    if not isinstance(unit, str):
        raise Unreadable('unit_name_invalid')
    template = unit.split('@', 1)[0] + '@.' + unit.rsplit('.', 1)[-1] if '@' in unit else unit
    return unit in inventory or template in inventory


def _unit_property(unit, name):
    try:
        done = subprocess.run(['systemctl', 'show', '--value', '--property=' + name, unit],
                              capture_output=True, text=True, timeout=UNIT_OBSERVATION_TIMEOUT,
                              stdin=subprocess.DEVNULL)
        if done.returncode or len(done.stdout) > 64:
            raise ValueError('unit_property_unreadable')
        return done.stdout.strip()
    except Exception:
        raise Unreadable('unit_property_unreadable') from None


def _active_state(unit):
    state = _unit_property(unit, 'ActiveState')
    if state not in ('active', 'inactive', 'failed', 'activating', 'deactivating', 'reloading',
                     'maintenance', 'refreshing'):
        raise Unreadable('unit_state_unreadable')
    return state


def _unit_start(unit):
    value = _unit_property(unit, 'ExecMainStartTimestampMonotonic')
    if not re.fullmatch(r'[0-9]{1,20}', value):
        raise Unreadable('unit_start_unreadable')
    return int(value)


def _unit_health(unit):
    """One bounded read of the invocation's state and restart identity."""
    properties = ('ActiveState', 'SubState', 'NRestarts', 'ExecMainStartTimestampMonotonic')
    try:
        done = subprocess.run(['systemctl', 'show', '--property=' + ','.join(properties), unit],
                              capture_output=True, text=True, timeout=UNIT_OBSERVATION_TIMEOUT,
                              stdin=subprocess.DEVNULL)
        if done.returncode or len(done.stdout) > 256:
            raise ValueError('unit_health_unreadable')
        rows = [line.split('=', 1) for line in done.stdout.splitlines()]
        values = dict(rows)
        if len(rows) != len(properties) or set(values) != set(properties):
            raise ValueError('unit_health_unreadable')
        if values['ActiveState'] != 'active' or values['SubState'] != 'running' or any(
                not re.fullmatch(r'[0-9]{1,20}', values[name]) for name in properties[2:]):
            raise ValueError('unit_health_unreadable')
        return (values['ActiveState'], values['SubState'],
                int(values['NRestarts']), int(values['ExecMainStartTimestampMonotonic']))
    except Exception:
        raise Unreadable('unit_health_unreadable') from None


def _boot_id():
    try:
        with pathlib.Path('/proc/sys/kernel/random/boot_id').open() as stream:
            value = stream.read(64).strip()
        if not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', value):
            raise ValueError('boot_id_unreadable')
        return value.replace('-', '')
    except Exception:
        raise Unreadable('boot_id_unreadable') from None


def _loaded_unit_names():
    try:
        done = subprocess.run(['systemctl', 'list-units', '--all', '--plain', '--no-legend', '--no-pager'],
                              capture_output=True, text=True, timeout=UNIT_OBSERVATION_TIMEOUT,
                              stdin=subprocess.DEVNULL)
        if done.returncode or len(done.stdout) > 1048576:
            raise ValueError('unit_inventory_unreadable')
        return {line.split()[0] for line in done.stdout.splitlines() if line.strip()}
    except Exception:
        raise Unreadable('unit_inventory_unreadable') from None


def _observed_units(inventory):
    # Template definitions remain in the inventory match, but only instances run.
    units = set(inventory) | {unit for unit in _loaded_unit_names() if _in_inventory(unit, inventory)}
    if len(units) > MAX_UNITS:
        raise Unreadable('lane_record_bound')
    if any(not _unit_name_valid(unit, template=True) for unit in units):
        raise Unreadable('unit_name_invalid')
    return sorted(unit for unit in units if not unit.rsplit('.', 1)[0].endswith('@'))


def _prepare_units():
    try:
        boot_id = _boot_id()
    except Exception:
        raise Unreadable('boot_id_unreadable') from None
    start = time.monotonic_ns() // 1000
    try:
        units = _observed_units(_kit_backed_units())
        states = {unit: _active_state(unit) for unit in units}
    except Exception:
        raise Unreadable('unit_state_unreadable') from None
    return {'boot_id': boot_id, 'monotonic_us': start, 'states': states}


def _restore_units(record, inventory, restarted):
    before = record.get('unit_baseline')
    if not isinstance(before, dict) or not isinstance(before.get('states'), dict):
        raise Unreadable('unit_state_unreadable')
    states = before['states']
    if len(states) > MAX_UNITS or any(state not in ('active', 'inactive', 'failed') for state in states.values()):
        raise Unreadable('unit_state_unreadable')
    try:
        boot = _boot_id()
        if not re.fullmatch(r'[0-9a-f]{32}', before['boot_id']) or not re.fullmatch(r'[0-9a-f]{32}', boot):
            raise ValueError('boot_id_unreadable')
    except Exception:
        raise Unreadable('boot_id_unreadable') from None
    start = before.get('monotonic_us')
    if type(start) is not int or start < 0:
        raise Unreadable('unit_start_unreadable')
    units = _observed_units(inventory)
    if any(unit not in states for unit in units):
        raise Unreadable('unit_state_unreadable')
    later = set()
    for unit in units:
        try:
            timestamp = _unit_start(unit)
            if type(timestamp) is not int or timestamp < 0:
                raise ValueError('unit_start_unreadable')
        except Exception:
            raise Unreadable('unit_start_unreadable') from None
        if boot != before['boot_id'] or timestamp > start:
            later.add(unit)
    selected = restarted | later
    if any(not _unit_name_valid(unit) or not _in_inventory(unit, inventory) for unit in selected):
        raise Unreadable('unit_name_invalid')
    if any(unit not in states for unit in selected):
        raise Unreadable('unit_state_unreadable')
    left_as_before = {unit: states[unit] for unit in sorted(selected) if states[unit] in ('inactive', 'failed')}
    for unit, state in left_as_before.items():
        try:
            current = _active_state(unit)
        except Exception:
            raise Unreadable('unit_state_unreadable') from None
        if current != state:
            raise Unreadable('unit_state_changed')
    return sorted(unit for unit in selected if states[unit] == 'active'), left_as_before


def _restarted_kit_units(tx, inventory=None):
    import om_release
    restarted = set()
    if tx.relay and tx.relay.get('state') in ('restarted', 'failed'):
        # A failed restart may already have changed the invocation.
        restarted.add(om_release.RELAY_UNIT)
    om_comms = getattr(tx, 'om_comms', None)
    if isinstance(om_comms, dict) and om_comms.get('state') in ('restarted', 'failed'):
        restarted.add(om_release.OM_COMMS_UNIT)
    for receipt in [tx.browser, *tx.browsers.values()]:
        if receipt and receipt.get('state') == 'restarted':
            restarted.update(receipt.get('restarted_units', receipt.get('units', ())))
    for phase in tx.phases:
        restarted.update(phase.get('restarted_units', ()))
        restarted.update((phase.get('effect') or {}).get('restarted_units', ()))
    if not restarted:
        return set()
    inventory = _kit_backed_units() if inventory is None else inventory
    return {unit for unit in restarted if _in_inventory(unit, inventory)}


def _irreversible(tx, *, restarted_units=None):
    for cls in ('GENERATED_CONFIG', 'RUNTIME_POLICY'):
        if tx.changes.get(cls) or (cls == 'RUNTIME_POLICY' and tx.runtime_policy_staged):
            return cls
    if tx.maintenance or tx.maintenance_scope or any(
            p.get('name') == 'maintenance' and p.get('status') != 'skipped' for p in tx.phases):
        return 'maintenance'
    try:
        if restarted_units is None:
            _restarted_kit_units(tx)
    except Exception:
        return 'units'  # Cannot prove that a recorded restart is outside the kit.
    migrations = [p for p in tx.phases if p.get('name') == 'admin-migrate']
    if not migrations:
        return 'admin-migrate'
    for phase in migrations:
        effect = phase.get('effect')
        if not isinstance(effect, dict) or effect.get('known') is not True or effect.get('changed') is not False:
            return 'admin-migrate'
    engine = getattr(tx, 'browser_engine', None)
    if not isinstance(engine, dict) or engine.get('state') not in ('absent', 'current'):
        return 'browser-engine'
    hermes = getattr(tx, 'hermes', None)
    if not isinstance(hermes, dict) or hermes.get('state') != 'current' or hermes.get('managed_changed') is not False:
        return 'hermes'
    for phase in tx.phases:
        if phase.get('name') == 'reconcile-config':
            effect = phase.get('effect')
            if not isinstance(effect, dict) or effect.get('known') is not True or effect.get('changed') is not False:
                return 'reconcile-config'
    return None


def _exchange(left, right):
    """Atomic or refused: there is deliberately no two-rename fallback."""
    import om_install
    om_install.exchange_dirs(left, right)


def _checkpoint(record, step):
    record['restore']['step'] = step
    save(record)


def _inode(path):
    info = path.stat()
    return [info.st_dev, info.st_ino]


def recovery_step(record):
    """Observe which side of the single exchange ran, including its journal gap."""
    restore, snapshot = record['restore'], _snapshot(record)
    if restore['failed_path'] != str(snapshot) or restore['runner_path'] not in (str(snapshot), str(INSTALLED)):
        raise Unreadable('recovery_paths')
    if restore['runner_path'] == str(snapshot) and \
            _inode(INSTALLED) == restore['candidate_inode'] and claimed_identity(INSTALLED) == record['candidate'] and \
            _inode(snapshot) == restore['prior_inode'] and identity(snapshot) == record['prior']:
        return 'restore_intent_recorded'
    if _inode(INSTALLED) == restore['prior_inode'] and identity(INSTALLED) == record['prior'] and \
            _inode(snapshot) == restore['candidate_inode']:
        return 'restored_unaccepted'
    raise Unreadable('recovery_identity')


def _aliases(record):
    import om_install
    for name in om_install.ALIASES:
        target, alias = INSTALLED / 'bin' / name, BINDIR / name
        if alias.is_symlink():
            if os.readlink(alias) != str(target):
                raise Unreadable('alias_unsafe')
        elif alias.exists():
            raise Unreadable('alias_unsafe')
        if not target.exists():
            # A prior kit may not provide a newer alias. Remove only that managed
            # symlink, never a foreign symlink, regular file or retained kit.
            if alias.is_symlink():
                alias.unlink()
                _fsync_dir(alias.parent)
            continue
        _protected(target)
        if not target.is_file():
            raise Unreadable('alias_unsafe')
        temp = alias.with_name('.' + name + '.lane-' + record['transaction_id'])
        if temp.is_symlink():
            if os.readlink(temp) != str(target):
                raise Unreadable('alias_temp_unsafe')
        elif temp.exists():
            raise Unreadable('alias_temp_unsafe')
        else:
            temp.symlink_to(target)
        os.replace(temp, alias)
        _fsync_dir(alias.parent)


def _restart_units(record):
    """Use only the forward intent's inventory, never render from the restored kit."""
    import om_release
    restore = record['restore']
    units, progress = restore['units'], restore['unit_progress']
    if not isinstance(units, list) or any(not _unit_name_valid(unit) for unit in units) or \
            units != sorted(set(units)):
        raise Unreadable('restore_units')
    if not isinstance(progress, dict) or any(unit not in units or state not in ('running', 'done', 'failed')
                                             for unit, state in progress.items()):
        raise Unreadable('restore_unit_progress')
    if not units:
        return
    observations = restore.setdefault('unit_observations', {})
    _checkpoint(record, 'units')
    for unit in units:
        if progress.get(unit) == 'done':
            continue
        if progress.get(unit) == 'failed':
            raise Unreadable('restore_unit_failed')
        progress[unit] = 'running'
        save(record)
        try:
            done = subprocess.run(['systemctl', 'restart', unit], timeout=om_release.RELAY_RESTART_TIMEOUT,
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if done.returncode != 0:
                raise Unreadable('restore_unit_failed')
            health = _unit_health(unit)
            if health[:2] != ('active', 'running'):
                raise Unreadable('restore_unit_failed')
            observations[unit] = list(health)
        except Exception:
            progress[unit] = 'failed'
            save(record)
            raise
        progress[unit] = 'done'
        save(record)
    # One delay and one read per unit, including durably done units on recovery.
    time.sleep(UNIT_SETTLE_SECONDS)
    for unit in units:
        try:
            health = _unit_health(unit)
            if health[:2] != ('active', 'running') or list(health) != observations.get(unit):
                raise Unreadable('restore_unit_failed')
        except Exception:
            progress[unit] = 'failed'
            save(record)
            raise Unreadable('restore_unit_failed') from None


def _touches_orca(tx) -> bool:
    if getattr(tx, 'runtime_policy_staged', False) or (getattr(tx, 'changes', None) or {}).get('RUNTIME_POLICY'):
        return True
    if getattr(tx, 'pending_activation_unknown', False):
        return True
    pa = getattr(tx, 'pending_activation', False)
    if pa is True or (isinstance(pa, (list, tuple, set)) and any('orca' in str(item).lower() for item in pa)):
        return True
    if 'orca' in str(getattr(tx, 'maintenance_scope', '') or '').lower():
        return True
    return False


def hold_reason_for_return(record, tx) -> str | None:
    """Return a durable HOLD reason when automatic return is forbidden or unproved, else None."""
    if record.get('status') == 'RESTORE':
        return 'active_restore'
    if not record.get('restorable', bool(record.get('snapshot'))):
        return 'no_retained_prior'
    if not record.get('prior_recover_capable'):
        return 'prior_recover_unsupported'
    if _leftover_old_dirs(INSTALLED.parent):
        return 'leftover_old_copy'
    irreversible = _irreversible(tx)
    if irreversible:
        return 'irreversible_effect:' + irreversible
    if _touches_orca(tx):
        return 'orca_restart_required'
    try:
        snapshot = _snapshot(record)
        if identity(snapshot) != record['prior'] or record.get('snapshot_manifest_sha256') != record['prior']['manifest_sha256']:
            return 'prior_snapshot_unverified'
        expected_runner = record.get('prior_runner_sha256')
        runner = snapshot / 'lib/om_release_lane.py'
        _protected(runner)
        if not expected_runner or not HEX.fullmatch(expected_runner) or digest(runner.read_bytes()) != expected_runner:
            return 'prior_snapshot_unverified'
    except Exception:
        return 'prior_snapshot_unverified'
    if not AUTO_RETURN_ENABLED:
        return 'auto_return_disabled'
    return None


def _finish_restored(record, *, observed=False):
    """Post-exchange only: aliases, units, prior re-verification; never a second kit move."""
    try:
        if not observed and recovery_step(record) != 'restored_unaccepted':
            raise Unreadable('restored_identity')
        record['restore']['state'] = 'restored_unaccepted'
        record['restore']['runner_path'] = str(INSTALLED)
        record['restore']['recovery_command'] = _recovery_command(INSTALLED, record['transaction_id'])
        if record['restore'].get('step') != 'pod_restore':
            _checkpoint(record, 'aliases')
            _aliases(record)
            _restart_units(record)
            _checkpoint(record, 'reverify')
        if identity(INSTALLED) != record['prior']:
            return _finish(record, 'FAILED', 'restore_failed')
        import om_kit
        failures, partial = om_kit.integrity(INSTALLED)
        if partial or failures:
            return _finish(record, 'FAILED', 'restore_failed')
        if POD_PLACE_ENABLED and isinstance(record.get('pod'), dict) and record['pod'].get('snapshot_path'):
            if record['restore'].get('step') != 'pod_restore':
                _checkpoint(record, 'pod_restore')
            pod_res = restore_pod(record)
            if pod_res.get('code') == 'pod_superseded':
                return pod_res
            pstate = (pod_res.get('pod') or {}).get('state')
            if pstate == 'restored':
                return _finish(record, 'FAILED_RESTORED', '')
            if pstate in ('waiting_restore', 'unfinished'):
                return _result(record, pstate, recovery='pod_restore')
            return _finish(record, 'FAILED', 'pod_restore_failed')
        return _finish(record, 'FAILED_RESTORED', '')
    except Exception:
        return _finish(record, 'FAILED', 'restore_failed')


def restore(record):
    """Existing intent only: flushed exchange from the kept prior copy."""
    try:
        state = recovery_step(record)
    except Unreadable:
        return _finish(record, 'FAILED', 'restore_failed')
    except Exception:
        return _result(record, 'restore_state_unreadable')
    try:
        if state == 'restore_intent_recorded':
            from om_install import require_docker_free_kit
            snapshot = _snapshot(record)
            try:
                require_docker_free_kit(snapshot, 'dev', required=True)
            except (OSError, ValueError):
                return _finish(record, 'HOLD', 'restore_kit_incompatible')
            _checkpoint(record, 'exchange')
            try:
                _exchange(INSTALLED, snapshot)
            except OSError:
                return _finish(record, 'HOLD', 'atomic_exchange_unavailable')
            _fsync_dir(INSTALLED.parent)
            _fsync_dir(snapshot.parent)
            _retarget_sys_path(snapshot / 'lib', INSTALLED / 'lib')
        record['restore']['state'] = 'restored_unaccepted'
        record['restore']['runner_path'] = str(INSTALLED)
        record['restore']['recovery_command'] = _recovery_command(INSTALLED, record['transaction_id'])
        _checkpoint(record, 'handoff')
        return _result(record, recovery='restored_unaccepted')
    except Exception:
        return _finish(record, 'FAILED', 'restore_failed')


def _invoke_prior_recover(snapshot, transaction_id):
    return subprocess.run(
        [sys.executable, '-I', str(snapshot / 'lib/om_release_lane.py'), 'recover',
         '--transaction', transaction_id, '--json'],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300,
    )


def run_pending_recover(result):
    """After releasing the management lock, invoke the kept prior copy for a saved RESTORE intent."""
    if not isinstance(result, dict) or result.get('recovery') != 'restore_intent_recorded':
        return result
    if 'om_orca_update' in sys.modules and getattr(sys.modules['om_orca_update'], '_MANAGEMENT_DEPTH', 0):
        raise LaneHold('management_lock_still_held')
    record = result.get('record') or load()
    if not isinstance(record, dict) or record.get('status') != 'RESTORE':
        return _result(record, 'recovery_state_invalid')
    try:
        runner_kit = INSTALLED if recovery_step(record) == 'restored_unaccepted' else _snapshot(record)
    except Exception:
        runner_kit = _snapshot(record)
    try:
        done = _invoke_prior_recover(runner_kit, record['transaction_id'])
    except (OSError, subprocess.SubprocessError):
        done = None
    updated = load() or record
    if updated.get('status') == 'RESTORE':
        code = 'lock_busy' if (done is not None and 'lock_busy' in (done.stdout or '')) else 'recovery_incomplete'
        return _result(updated, code, recovery='restore_intent_recorded',
                       recovery_command=_effective_recovery_command(updated))
    return _result(updated)


def evaluate_and_settle(record, *, tx=None, child_exit=None, check_command=None, check_admission=None):
    """Run the unified verdict; settle COMPLETE/HOLD, or save RESTORE intent for post-unlock recovery."""
    if record.get('status') == 'RESTORE':
        return _result(record, 'active_restore', recovery='restore_intent_recorded')
    record.update(status='ACCEPT', phase='ACCEPT')
    save(record)
    res = verdict(record, tx=tx, child_exit=child_exit, check_command=check_command, check_admission=check_admission)
    record['checks'] = res['checks']
    if res['unrelated_failed_units']:
        record['unrelated_failed_units'] = res['unrelated_failed_units']
    if res['outcome'] == 'unknown':
        return _finish(record, 'HOLD', res['reason'] or 'verdict_unknown')
    if res['outcome'] == 'pass':
        return _finish(record, 'COMPLETE', '')
    if tx is None:
        try:
            tx = _transaction(record)
        except Exception:
            return _finish(record, 'HOLD', 'transaction_unknown')
    hold = hold_reason_for_return(record, tx)
    if hold:
        return _finish(record, 'HOLD', hold)
    try:
        inventory = _kit_backed_units()
        restarted = _restarted_kit_units(tx, inventory)
        units, left_as_before = _restore_units(record, inventory, restarted)
    except Unreadable as error:
        return _finish(record, 'HOLD', str(error))
    except Exception:
        return _finish(record, 'HOLD', 'irreversible_effect:units')
    snapshot = _snapshot(record)
    record.update(status='RESTORE', phase='RESTORE', restore={
        'state': 'restore_intent_recorded', 'step': 'exchange', 'installed_path': str(INSTALLED),
        'snapshot_path': str(snapshot), 'failed_path': str(snapshot), 'runner_path': str(snapshot),
        'runner_sha256': record['prior_runner_sha256'],
        'runner_manifest_sha256': record['prior']['manifest_sha256'],
        'recovery_command': _recovery_command(snapshot, record['transaction_id']),
        'prior_inode': _inode(snapshot), 'candidate_inode': _inode(INSTALLED),
        'prior_manifest_sha256': record['prior']['manifest_sha256'],
        'failed_manifest_sha256': record['candidate']['manifest_sha256'], 'checks': {},
        'units': units, 'left_as_before': left_as_before, 'unit_progress': {}})
    save(record)
    return _result(record, recovery='restore_intent_recorded')


def _runner_record(transaction, kit):
    record = load()
    if record is None:
        return None, 'recovery_record_unreadable', None
    if record['transaction_id'] != transaction:
        return record, 'recovery_transaction_mismatch', None
    if record.get('status') in SETTLED:
        return record, 'already_settled', None
    restore_info = record.get('restore') or {}
    if not isinstance(restore_info, dict):
        return record, 'recovery_state_unreadable', None
    step = None
    if record.get('status') == 'RESTORE':
        try:
            step = recovery_step(record)
        except Exception:
            return record, 'recovery_state_unreadable', None
    expected = _expected_runner_path(record, step)
    if str(kit) != expected:
        cmd = _recovery_command(expected, transaction) if expected else None
        return record, 'recovery_runner_path_mismatch', cmd
    return record, '', None


def _require_live_settings():
    """Require a readable, valid live /etc/om/settings.toml regardless of runner location (never fallback_values)."""
    if _SETTINGS_ERROR is not None:
        return False
    import om_settings
    try:
        om_settings.load(om_settings.SETTINGS_PATH, allow_missing=False, owner_uid=0, check_mode=True, check_account=True)
    except (om_settings.SettingsError, OSError):
        return False
    return True


def recover(transaction, kit=None):
    """The kept prior copy executes the flushed swap back and finishes reconciliation."""
    if os.geteuid() != 0:
        return _result(code='recovery_root_required')
    kit = pathlib.Path(__file__).resolve().parents[1] if kit is None else pathlib.Path(kit)
    record, code, cmd = _runner_record(transaction, kit)
    if code:
        return _result(record, code, recovery_command=cmd)
    if record['status'] in SETTLED:
        return _result(record, 'already_settled')
    if record['status'] != 'RESTORE':
        return _result(record, 'recovery_state_invalid')
    if not _require_live_settings():
        return _result(record, 'settings_unreadable', omit_recovery_command=True)
    try:
        step = recovery_step(record)
    except Exception:
        return _result(record, 'recovery_state_unreadable')
    try:
        restore_info = record['restore']
        expected_sha = restore_info.get('runner_sha256')
        expected_manifest = restore_info.get('runner_manifest_sha256')
        if expected_sha:
            if not HEX.fullmatch(expected_sha):
                return _result(record, 'recovery_runner_unreadable')
            mismatch = digest((kit / 'lib/om_release_lane.py').read_bytes()) != expected_sha
            if not mismatch and step in ('restore_intent_recorded', 'restored_unaccepted'):
                mismatch = identity(kit) != record['prior']
        else:
            if not HEX.fullmatch(expected_manifest or ''):
                return _result(record, 'recovery_runner_unreadable')
            mismatch = digest((kit / MANIFEST_FILE).read_bytes()) != expected_manifest
    except Unreadable:
        mismatch = True
    except Exception:
        return _result(record, 'recovery_runner_unreadable')
    import om_install  # noqa: F401
    import om_kit  # noqa: F401
    try:
        import omctl.cli  # noqa: F401
    except ImportError:
        pass
    import om_release
    from om_core import HOSTS, require_host
    require_host(HOSTS['dev'])
    try:
        with om_release.transaction_lock('dev'):
            current, code, cmd = _runner_record(transaction, kit)
            if code:
                return _result(current, code, recovery_command=cmd)
            if current['status'] in SETTLED:
                return _result(current, 'already_settled')
            if current != record:
                return _result(current, 'recovery_state_invalid')
            try:
                step = recovery_step(current)
            except Exception:
                return _result(current, 'recovery_state_unreadable')
            if mismatch:
                return _finish(current, 'FAILED', 'recovery_runner_unverified')
            if step == 'restore_intent_recorded':
                res = restore(current)
                if res['status'] in SETTLED:
                    return res
                current = load() or current
            return _finish_restored(current, observed=True)
    except (BlockingIOError, ValueError) as error:
        if isinstance(error, BlockingIOError) or 'Another operation' in str(error) or 'management lock' in str(error):
            return _result(code='lock_busy')
        raise


def boot_resume():
    """Bounded one-try boot resume for an existing RESTORE transaction; dormant while BOOT_RESUME_ENABLED is False."""
    if not BOOT_RESUME_ENABLED:
        return _result(code='boot_resume_disabled')
    if os.geteuid() != 0:
        return _result(code='recovery_root_required')
    lstate, record = read_record()
    if lstate == 'missing':
        return _result(code='no_active_restore')
    if lstate != 'good':
        return _result(code='recovery_record_unreadable')
    if record.get('status') != 'RESTORE':
        return _result(record, 'no_active_restore')
    if not _require_live_settings():
        return _result(record, 'settings_unreadable', omit_recovery_command=True)
    import om_release
    from om_core import HOSTS, require_host
    require_host(HOSTS['dev'])
    pending = None
    try:
        with om_release.transaction_lock('dev'):
            lstate, current = read_record()
            if lstate == 'missing':
                return _result(code='no_active_restore')
            if lstate != 'good':
                return _result(code='recovery_record_unreadable')
            if current.get('status') != 'RESTORE':
                return _result(current, 'no_active_restore')
            if POD_PLACE_ENABLED and (current.get('restore') or {}).get('step') == 'pod_restore' and _pod_pending(current):
                return resume_pod(_locked=True)
            attempts = current.get('boot_resume_attempts', 0)
            if not isinstance(attempts, int) or isinstance(attempts, bool) or attempts < 0:
                return _finish(current, 'HOLD', 'boot_resume_state_invalid')
            if attempts >= 1:
                return _finish(current, 'HOLD', 'boot_resume_exhausted')
            current['boot_resume_attempts'] = attempts + 1
            save(current)
            pending = _result(current, recovery='restore_intent_recorded')
    except (BlockingIOError, ValueError) as error:
        if isinstance(error, BlockingIOError) or 'Another operation' in str(error) or 'management lock' in str(error):
            return _result(record, 'lock_busy')
        raise
    return run_pending_recover(pending)


def _pod_pending(record) -> bool:
    pod = record.get('pod') if isinstance(record, dict) else None
    if not isinstance(pod, dict):
        return False
    if pod.get('state') in ('waiting_place', 'waiting_restore', 'unfinished') or bool(pod.get('in_flight_attempt_id')):
        return True
    return (record.get('status') == 'RESTORE' and (record.get('restore') or {}).get('step') == 'pod_restore'
            and pod.get('state') != 'failed')


def _require_pod_context(home, current_release_root, env) -> tuple[pathlib.Path, pathlib.Path, dict]:
    if home is None or current_release_root is None or env is None or not isinstance(env, dict):
        raise LaneHold('pod_context_missing')
    h_path, r_path = pathlib.Path(home), pathlib.Path(current_release_root)
    if not h_path.is_absolute() or not r_path.is_absolute():
        raise LaneHold('pod_context_missing')
    import om_pod_install
    clean_env = {k: str(v) for k, v in env.items() if k in om_pod_install._PATH_ENV_KEYS and isinstance(v, str)}
    return h_path, r_path, clean_env


def _pod_elapsed_seconds(pod: dict, *, now=None, fallback_at: str | None = None) -> int:
    raw = pod.get('first_deferred_at') or (fallback_at if pod.get('in_flight_attempt_id') else None)
    if not isinstance(raw, str) or not raw:
        return 0
    try:
        from datetime import datetime
        return max(0, int(((now or iso_now()) - datetime.fromisoformat(raw)).total_seconds()))
    except ValueError:
        return 0


def _defer_pod_command(transaction_id: str) -> str:
    return ('sudo python3 -I ' + str(INSTALLED / 'lib/om_release_lane.py')
            + ' defer-pod --transaction ' + transaction_id)


def _can_defer_pod_directly(record) -> bool:
    if not isinstance(record, dict) or not isinstance(record.get('transaction_id'), str):
        return False
    pod = record.get('pod')
    if not isinstance(pod, dict) or not _pod_pending(record):
        return False
    if record.get('status') == 'RESTORE' and (record.get('restore') or {}).get('step') != 'pod_restore':
        return False
    return pod.get('state') in ('waiting_place', 'waiting_restore') and not pod.get('in_flight_attempt_id')


def pod_status(record=None, *, now=None) -> dict:
    """Report current Pod lane state, stored wait duration, and 300 s escalation verdict."""
    rec = load() if record is None else record
    pod = rec.get('pod') if isinstance(rec, dict) else None
    if not isinstance(pod, dict):
        return {'present': False, 'pending': False, 'state': None, 'status_text': '',
                'escalate_to_lead': False, 'urgent_bypass_command': None}
    state = 'unfinished' if pod.get('in_flight_attempt_id') else pod.get('state')
    text = 'unfinished' if state == 'unfinished' else (pod.get('status_text') or '')
    pending = state in ('waiting_place', 'waiting_restore', 'unfinished') or _pod_pending(rec)
    wait_s = _pod_elapsed_seconds(pod, now=now, fallback_at=rec.get('updated_at'))
    return {'present': True, 'pending': pending, 'state': state, 'phase': pod.get('phase'), 'status_text': text,
            'wait_seconds': wait_s, 'first_deferred_at': pod.get('first_deferred_at'),
            'escalate_to_lead': (pending and wait_s >= POD_WAIT_REPORT_SECONDS), 'blocker': pod.get('blocker'),
            'next_try': pod.get('next_try') or POD_RETRY_NEXT_TRY, 'attempt_id': pod.get('attempt_id'),
            'snapshot_path': pod.get('snapshot_path'),
            'urgent_bypass_command': (_defer_pod_command(rec['transaction_id']) if _can_defer_pod_directly(rec) else None)}


def snapshot_pod_prior(
    record, *, home, current_release_root, env, owner_uid=None, owner_gid=None, machine_lock_version=None,
) -> dict:
    """Capture verified prior Pod snapshot into ROLLBACK/pod-<tx> before candidate Pod placement."""
    if not POD_PLACE_ENABLED:
        raise LaneHold('pod_place_disabled')
    h_path, r_path, env_d = _require_pod_context(home, current_release_root, env)
    import om_pod_install
    dest = ROLLBACK / ('pod-' + record['transaction_id'])
    snap = om_pod_install.snapshot_prior(dest, home=h_path, env=env_d, owner_uid=owner_uid,
                                         owner_gid=owner_gid, machine_lock_version=machine_lock_version)
    record['pod'] = {
        'snapshot_path': str(dest), 'snapshot_manifest_sha256': snap['snapshot_manifest_sha256'],
        'prior_present': snap['present'], 'prior_receipt_schema': snap['receipt_schema'],
        'prior_version': snap['version'], 'prior_machine_lock_version': machine_lock_version,
        'home': str(h_path), 'current_release_root': str(r_path), 'env': env_d,
        'phase': 'snapshot', 'state': 'snapshot_taken', 'status_text': '', 'attempt_id': None,
        'in_flight_attempt_id': None, 'first_deferred_at': None, 'blocker': None,
        'next_try': POD_RETRY_NEXT_TRY, 'candidate_bundle_digest': None, 'candidate_launcher_digest': None,
    }
    save(record)
    return snap


def _pod_guard(tx_id: str, attempt_id: str, expected_phase: str):
    def _guard(_att):
        lstate, live = read_record()
        if lstate != 'good' or live.get('transaction_id') != tx_id or not isinstance(live.get('pod'), dict):
            return 'lane_transaction_changed'
        lpod = live['pod']
        if lpod.get('attempt_id') != attempt_id or lpod.get('phase') != expected_phase:
            return 'attempt_superseded'
        lpod['in_flight_attempt_id'] = attempt_id
        save(live)
        return None
    return _guard


def _live_pod_matches(live, att: dict, phase: str) -> bool:
    return (isinstance(live, dict) and live.get('transaction_id') == att.get('transaction_id')
            and isinstance(live.get('pod'), dict) and live['pod'].get('attempt_id') == att.get('attempt_id')
            and live['pod'].get('phase') == phase)


def _is_clean_prewrite_refusal(exc: Exception) -> bool:
    import om_pod_install
    return (isinstance(exc, om_pod_install.PodInstallPrewriteRefusal)
            and getattr(exc, 'code', None) in om_pod_install.PREWRITE_REFUSAL_CODES)


def _pod_superseded_reply(live, fallback, pod_result=None) -> dict:
    rec = live if isinstance(live, dict) else fallback
    pr = pod_result if isinstance(pod_result, dict) else {'action': 'superseded', 'written': False, 'reason': 'attempt_superseded'}
    return {**_result(rec, 'pod_superseded'), 'pod_result': pr, 'pod': pod_status(rec)}


def _run_pod_phase(
    record, phase: str, *, release_root=None, home=None, current_release_root=None, env=None,
    owner_uid=None, proc_root=pathlib.Path('/proc'), attempt=None, timeout: float = 60.0,
    _allow_disabled: bool = False,
) -> dict:
    if not POD_PLACE_ENABLED and not _allow_disabled:
        raise LaneHold('pod_place_disabled')
    pod = record.get('pod')
    if not isinstance(pod, dict) or not pod.get('snapshot_path'):
        raise LaneHold('pod_snapshot_missing')
    h_path, r_path, env_d = _require_pod_context(
        pod.get('home') if home is None else home,
        pod.get('current_release_root') if current_release_root is None else current_release_root,
        pod.get('env') if env is None else env,
    )
    import om_pod_install
    if attempt is None:
        if pod.get('in_flight_attempt_id'):
            pod.update(state='unfinished', status_text='unfinished')
        aid = om_pod_install.new_attempt_id()
        pod.update(phase=phase, attempt_id=aid, in_flight_attempt_id=None, home=str(h_path),
                   current_release_root=str(r_path), env=env_d)
        if phase == 'place' and release_root is not None:
            try:
                ver = om_pod_install.verify_release_source(pathlib.Path(release_root))
                py = pathlib.Path(getattr(sys, '_base_executable', None) or sys.executable)
                lbytes = om_pod_install.launcher_template(py, om_pod_install.resolve_paths(h_path, env=env_d)['canonical'])
                pod['candidate_bundle_digest'] = ver['bundle_digest']
                pod['candidate_launcher_digest'] = om_pod_install._sha256(lbytes)
            except Exception:
                pass
        save(record)
        exp_rel = om_pod_install._read_installed_os_release(pathlib.Path(release_root) if phase == 'place' else r_path)
        att = {'transaction_id': record['transaction_id'], 'attempt_id': aid, 'phase': phase,
               'current_release_root': str(r_path), **({'expected_os_release': exp_rel} if exp_rel else {})}
    else:
        att = dict(attempt)
    guard = _pod_guard(str(att.get('transaction_id', '')), str(att.get('attempt_id', '')), phase)
    try:
        if phase == 'place':
            res = om_pod_install.place_as_owner(
                pathlib.Path(release_root), home=h_path, env=env_d,
                expected_release_owner_uid=(ROOT_UID if os.geteuid() == 0 else None),
                owner_uid=owner_uid, proc_root=proc_root, attempt=att, guard_check=guard,
                next_try=POD_RETRY_NEXT_TRY, timeout=timeout,
            )
        else:
            res = om_pod_install.restore_as_owner(
                pathlib.Path(pod['snapshot_path']), home=h_path, env=env_d,
                expected_manifest_sha256=pod.get('snapshot_manifest_sha256'),
                expected_snapshot_uid=(ROOT_UID if os.geteuid() == 0 else None),
                allowed_current_digests=({pod['candidate_bundle_digest']} if pod.get('candidate_bundle_digest') else set()),
                allowed_current_launchers=({pod['candidate_launcher_digest']} if pod.get('candidate_launcher_digest') else set()),
                owner_uid=owner_uid, proc_root=proc_root, attempt=att, guard_check=guard,
                next_try=POD_RETRY_NEXT_TRY, timeout=timeout,
            )
    except om_pod_install.PodInstallDeferred as exc:
        lstate, live = read_record()
        if lstate != 'good' or not _live_pod_matches(live, att, phase):
            return _pod_superseded_reply(live if lstate == 'good' else None, record)
        lpod = live['pod']
        was_unfinished = lpod.get('state') == 'unfinished'
        wstate = 'unfinished' if was_unfinished else ('waiting_place' if phase == 'place' else 'waiting_restore')
        wtext = 'unfinished' if was_unfinished else (POD_STATUS_WAITING_PLACE if phase == 'place' else POD_STATUS_WAITING_RESTORE)
        blk = {'kind': exc.blocker.get('kind'), 'pid': exc.blocker.get('pid'), 'name': exc.blocker.get('name')}
        lpod.update(state=wstate, phase=phase, status_text=wtext, in_flight_attempt_id=None,
                    first_deferred_at=(lpod.get('first_deferred_at') or iso_now().isoformat()),
                    blocker=blk, next_try=POD_RETRY_NEXT_TRY)
        save(live); record.clear(); record.update(live)
        return {**_result(record, wstate), 'pod_result': exc.to_dict(), 'pod': pod_status(record)}
    except om_pod_install.PodInstallError as exc:
        lstate, live = read_record()
        if lstate != 'good' or not _live_pod_matches(live, att, phase):
            return _pod_superseded_reply(live if lstate == 'good' else None, record)
        lpod = live['pod']
        was_unfinished = lpod.get('state') == 'unfinished'
        clean_prewrite = _is_clean_prewrite_refusal(exc)
        if was_unfinished or (lpod.get('in_flight_attempt_id') == att.get('attempt_id') and not clean_prewrite):
            lpod.update(state='unfinished', phase=phase, status_text='unfinished',
                        **({'in_flight_attempt_id': None} if clean_prewrite else {}),
                        first_deferred_at=(lpod.get('first_deferred_at') or iso_now().isoformat()),
                        blocker={'kind': 'unfinished', 'pid': None, 'name': None})
            code = 'unfinished'
        else:
            lpod.update(state='failed', status_text='pod_failed', in_flight_attempt_id=None)
            code = 'pod_failed'
        save(live); record.clear(); record.update(live)
        return {**_result(record, code), 'pod': pod_status(record)}
    lstate, live = read_record()
    if res.get('action') == 'superseded':
        if lstate == 'good' and _live_pod_matches(live, att, phase) and live['pod'].get('in_flight_attempt_id') == att.get('attempt_id'):
            live['pod']['in_flight_attempt_id'] = None
            save(live); record.clear(); record.update(live)
        return _pod_superseded_reply(live if lstate == 'good' else None, record, res)
    if lstate != 'good' or not _live_pod_matches(live, att, phase):
        return _pod_superseded_reply(live if lstate == 'good' else None, record)
    lpod = live['pod']
    done_state = 'placed' if phase == 'place' else 'restored'
    lpod.update(state=done_state, phase='done', status_text='', in_flight_attempt_id=None,
                first_deferred_at=None, blocker=None)
    if phase == 'place':
        if res.get('bundle_digest'): lpod['candidate_bundle_digest'] = res['bundle_digest']
        if res.get('launcher_digest'): lpod['candidate_launcher_digest'] = res['launcher_digest']
    save(live); record.clear(); record.update(live)
    return {**_result(record, 'pod_' + done_state), 'pod_result': res, 'pod': pod_status(record)}


def place_pod(record, release_root, **kw) -> dict:
    """Place candidate Pod through `as_owner` under the lane transaction with attempt identity."""
    return _run_pod_phase(record, 'place', release_root=release_root, **kw)


def restore_pod(record, **kw) -> dict:
    """Restore prior Pod offline through `as_owner` under the lane transaction with attempt identity."""
    return _run_pod_phase(record, 'restore', **kw)


def resume_pod(*, proc_root=pathlib.Path('/proc'), owner_uid=None, timeout: float = 60.0, _locked: bool = False) -> dict:
    """Idempotent recurring-safe retry for waiting or unfinished Pod placement/restore (changes nothing if still busy)."""
    if not POD_PLACE_ENABLED:
        return _result(code='pod_place_disabled')
    if not _locked:
        lstate, rec = read_record()
        if lstate != 'good' or not _pod_pending(rec):
            return _result(rec if lstate == 'good' else None, 'no_pending_pod')
    import contextlib, om_release
    try:
        lock_cm = contextlib.nullcontext() if _locked else om_release.transaction_lock('dev')
        with lock_cm:
            lstate, rec = read_record()
            if lstate != 'good' or not _pod_pending(rec):
                return _result(rec if lstate == 'good' else None, 'no_pending_pod')
            pod = rec['pod']
            is_restore = (rec.get('status') == 'RESTORE' or pod.get('phase') == 'restore' or pod.get('state') == 'waiting_restore')
            if is_restore:
                res = restore_pod(rec, proc_root=proc_root, owner_uid=owner_uid, timeout=timeout)
                if res.get('code') == 'pod_superseded':
                    return res
                pstate = (res.get('pod') or {}).get('state')
                if rec.get('status') == 'RESTORE' and (rec.get('restore') or {}).get('step') == 'pod_restore':
                    if pstate == 'restored':
                        _finish(rec, 'FAILED_RESTORED', '')
                    elif pstate == 'failed':
                        _finish(rec, 'FAILED', 'pod_restore_failed')
                return {**_result(rec, '' if rec['status'] == 'FAILED_RESTORED' else ('pod_restore_failed' if rec['status'] == 'FAILED' else (pstate or ''))),
                        'pod': pod_status(rec), 'pod_result': res.get('pod_result')}
            res = place_pod(rec, pathlib.Path(pod['current_release_root']), proc_root=proc_root, owner_uid=owner_uid, timeout=timeout)
            if res.get('code') == 'pod_superseded':
                return res
            pstate = (res.get('pod') or {}).get('state')
            if pstate == 'placed' and rec.get('status') == 'ACCEPT':
                _finish(rec, 'COMPLETE', '')
            return {**_result(rec, '' if rec['status'] == 'COMPLETE' else (pstate or '')),
                    'pod': pod_status(rec), 'pod_result': res.get('pod_result')}
    except (BlockingIOError, ValueError) as error:
        if isinstance(error, BlockingIOError) or 'Another operation' in str(error) or 'management lock' in str(error):
            return _result(code='lock_busy')
        raise


def _pod_defer_summary(transaction: str, *, is_restore: bool, snapshot_path: str | None, matched_copy: str | None = None) -> str:
    snap = snapshot_path or 'none'
    if is_restore:
        note = ('OS is already back on the earlier release and live Pod already matches the earlier copy'
                if matched_copy == 'prior'
                else 'OS is already back on the earlier release while Pod is still on the newer copy')
    elif matched_copy == 'candidate':
        note = 'Pod already matches the full candidate copy on disk'
    else:
        note = 'Pod was left on its earlier copy'
    return (f'Cleared the pending Pod wait for transaction {transaction} so an urgent OS installation can proceed '
            f'({note}); running Pod work was not ended and the earlier Pod snapshot was kept at {snap}.')


def defer_pod(transaction, *, proc_root=pathlib.Path('/proc'), owner_uid=None, timeout: float = 60.0) -> dict:
    """Documented urgent-repair way past a waiting Pod without ending running work or losing the prior snapshot."""
    if os.geteuid() != 0:
        return _result(code='recovery_root_required')
    if not _require_live_settings():
        lstate, rec = read_record()
        return _result(rec if lstate == 'good' else None, 'settings_unreadable', omit_recovery_command=True)
    import om_release
    from om_core import HOSTS, require_host
    require_host(HOSTS['dev'])
    try:
        with om_release.transaction_lock('dev'):
            lstate, record = read_record()
            if lstate == 'missing':
                return _result(code='no_pending_pod')
            if lstate != 'good':
                return _result(code='recovery_record_unreadable')
            if record['transaction_id'] != transaction:
                return _result(record, 'recovery_transaction_mismatch')
            pod = record.get('pod')
            if not isinstance(pod, dict):
                return _result(record, 'no_pending_pod')
            if not _pod_pending(record):
                if pod.get('deferred_reason') == 'pod_deferred_for_urgent_repair':
                    snap = pod.get('snapshot_path') or 'none'
                    return {**_result(record, 'already_deferred'), 'pod': pod_status(record),
                            'summary': f'Pending Pod wait for transaction {transaction} was already cleared for urgent OS installation; earlier Pod snapshot kept at {snap}.'}
                return {**_result(record, 'no_pending_pod'), 'pod': pod_status(record)}
            if record.get('status') == 'RESTORE' and (record.get('restore') or {}).get('step') != 'pod_restore':
                return {**_result(record, 'restore_in_progress'), 'pod': pod_status(record),
                        'summary': f'Refused to clear Pod wait for transaction {transaction} because OS recovery has not reached the Pod step yet.'}
            needs_verify = not (pod.get('state') in ('waiting_place', 'waiting_restore') and not pod.get('in_flight_attempt_id'))
            matched_copy = None
            if needs_verify:
                if POD_PLACE_ENABLED:
                    retry_res = resume_pod(proc_root=proc_root, owner_uid=owner_uid, timeout=timeout, _locked=True)
                    lstate2, record = read_record()
                    if lstate2 != 'good' or record.get('transaction_id') != transaction:
                        return _result(record if lstate2 == 'good' else None, 'recovery_state_invalid')
                    pod = record.get('pod')
                    if not isinstance(pod, dict):
                        return _result(record, 'recovery_state_invalid')
                    if not _pod_pending(record) and pod.get('state') in ('placed', 'restored'):
                        snap = pod.get('snapshot_path') or 'none'
                        return {**_result(record, 'pod_resumed', omit_recovery_command=True), 'pod': pod_status(record),
                                'pod_result': retry_res.get('pod_result'),
                                'summary': f'Retried Pod for transaction {transaction} and finished it cleanly; the lane is no longer waiting and the earlier Pod snapshot was kept at {snap}.'}
                import om_pod_install
                snap_path, home_val = pod.get('snapshot_path'), pod.get('home')
                env_val = pod.get('env') if isinstance(pod.get('env'), dict) else {}
                matched_copy = (om_pod_install.live_matches_known_copy(
                    pathlib.Path(snap_path), home=pathlib.Path(home_val), env=env_val,
                    expected_manifest_sha256=pod.get('snapshot_manifest_sha256'),
                    expected_snapshot_uid=ROOT_UID,
                    owner_uid=owner_uid,
                    candidate_bundle_digest=pod.get('candidate_bundle_digest'),
                    candidate_launcher_digest=pod.get('candidate_launcher_digest'),
                ) if (snap_path and home_val) else None)
                if matched_copy is None:
                    if pod.get('state') != 'unfinished':
                        pod.update(state='unfinished', status_text='unfinished')
                        save(record)
                    return {**_result(record, 'pod_unfinished_unverified'), 'pod': pod_status(record),
                            'summary': f'Refused to bypass unfinished Pod transaction {transaction} because live Pod files match neither the full earlier copy nor the full candidate; follow the manual Pod inspection steps in docs/run/MAINTAIN.md.'}
            is_restore = (record.get('status') == 'RESTORE' or pod.get('phase') == 'restore'
                          or pod.get('state') == 'waiting_restore')
            summary = _pod_defer_summary(transaction, is_restore=is_restore,
                                         snapshot_path=pod.get('snapshot_path'), matched_copy=matched_copy)
            pod.update(
                state='failed', phase='done', status_text='pod_deferred_for_urgent_repair',
                in_flight_attempt_id=None, deferred_reason='pod_deferred_for_urgent_repair',
                deferred_at=iso_now().isoformat(),
            )
            if record.get('status') in SETTLED:
                save(record)
            else:
                _finish(record, 'HOLD', 'pod_deferred_for_urgent_repair')
            return {**_result(record, 'pod_deferred'), 'pod': pod_status(record), 'summary': summary}
    except (BlockingIOError, ValueError) as error:
        if isinstance(error, BlockingIOError) or 'Another operation' in str(error) or 'management lock' in str(error):
            return _result(code='lock_busy')
        raise


def restore_pod_manual(transaction, *, proc_root=pathlib.Path('/proc'), owner_uid=None, timeout: float = 60.0) -> dict:
    """Explicit offline operator restore of the retained prior Pod snapshot; recurring checks will not re-place."""
    if os.geteuid() != 0:
        return _result(code='recovery_root_required', omit_recovery_command=True)
    if not _require_live_settings():
        lstate, rec = read_record()
        return _result(rec if lstate == 'good' else None, 'settings_unreadable', omit_recovery_command=True)
    import om_pod_install, om_release
    from om_core import HOSTS, require_host
    require_host(HOSTS['dev'])
    try:
        with om_release.transaction_lock('dev'):
            lstate, record = read_record()
            if lstate == 'missing':
                return _result(code='no_pod_snapshot', omit_recovery_command=True)
            if lstate != 'good':
                return _result(code='recovery_record_unreadable', omit_recovery_command=True)
            if record['transaction_id'] != transaction:
                return _result(record, 'recovery_transaction_mismatch', omit_recovery_command=True)
            pod = record.get('pod')
            if not isinstance(pod, dict) or not pod.get('snapshot_path'):
                return {**_result(record, 'no_pod_snapshot', omit_recovery_command=True), 'pod': pod_status(record)}
            if record.get('status') == 'RESTORE' and (record.get('restore') or {}).get('step') != 'pod_restore':
                return {**_result(record, 'restore_in_progress', omit_recovery_command=True), 'pod': pod_status(record),
                        'summary': f'Refused manual Pod restore for transaction {transaction} because OS recovery has not reached the Pod step yet.'}
            snap = pod['snapshot_path']
            if (pod.get('state') == 'restored' and pod.get('phase') == 'done'
                    and not pod.get('in_flight_attempt_id') and pod.get('home')):
                env_val = pod.get('env') if isinstance(pod.get('env'), dict) else {}
                matched = om_pod_install.live_matches_known_copy(
                    pathlib.Path(snap), home=pathlib.Path(pod['home']), env=env_val,
                    expected_manifest_sha256=pod.get('snapshot_manifest_sha256'),
                    expected_snapshot_uid=ROOT_UID, owner_uid=owner_uid,
                )
                if matched == 'prior':
                    if record.get('status') in SETTLED:
                        if not pod.get('manual_restored_at'):
                            pod.update(status_text='pod_manually_restored', manual_restored_at=iso_now().isoformat())
                            save(record)
                        return {**_result(record, 'already_restored', omit_recovery_command=True), 'pod': pod_status(record),
                                'summary': f'Prior Pod snapshot for transaction {transaction} is already restored from {snap}; recurring checks will not re-place the newer Pod.'}
                    pod.update(state='restored', phase='done', status_text='pod_manually_restored',
                               in_flight_attempt_id=None, first_deferred_at=None, blocker=None,
                               manual_restored_at=(pod.get('manual_restored_at') or iso_now().isoformat()))
                    if record.get('status') == 'RESTORE':
                        _finish(record, 'FAILED_RESTORED', '')
                    else:
                        _finish(record, 'HOLD', 'pod_manually_restored')
                    return {**_result(record, 'pod_restored', omit_recovery_command=True), 'pod': pod_status(record),
                            'summary': f'Settled prior Pod restore for transaction {transaction} from {snap}; recurring checks will not re-place the newer Pod until the next deliberate OS installation.'}
            res = _run_pod_phase(record, 'restore', proc_root=proc_root, owner_uid=owner_uid,
                                 timeout=timeout, _allow_disabled=True)
            if res.get('code') == 'pod_superseded':
                return res
            lstate2, live = read_record()
            if lstate2 == 'good' and live.get('transaction_id') == transaction:
                record = live
            pstate = (res.get('pod') or {}).get('state')
            if pstate == 'restored':
                record['pod'].update(state='restored', phase='done', status_text='pod_manually_restored',
                                     in_flight_attempt_id=None, first_deferred_at=None, blocker=None,
                                     manual_restored_at=iso_now().isoformat())
                if record.get('status') == 'RESTORE':
                    _finish(record, 'FAILED_RESTORED', '')
                elif record.get('status') not in SETTLED:
                    _finish(record, 'HOLD', 'pod_manually_restored')
                else:
                    save(record)
                return {**_result(record, 'pod_restored', omit_recovery_command=True), 'pod': pod_status(record),
                        'pod_result': res.get('pod_result'),
                        'summary': f'Restored prior Pod snapshot for transaction {transaction} offline from {snap}; recurring checks will not re-place the newer Pod until the next deliberate OS installation.'}
            if pstate in ('waiting_restore', 'unfinished'):
                return {**_result(record, pstate, omit_recovery_command=True), 'pod': pod_status(record),
                        'pod_result': res.get('pod_result'),
                        'summary': f'Pod restore for transaction {transaction} deferred ({pstate}); active Pod callers were not ended. Re-run restore-pod once active callers exit.'}
            return {**_result(record, 'pod_restore_failed', omit_recovery_command=True), 'pod': pod_status(record),
                    'summary': f'Failed to restore prior Pod snapshot for transaction {transaction}; inspect live Pod files and {snap}.'}
    except (BlockingIOError, ValueError) as error:
        if isinstance(error, BlockingIOError) or 'Another operation' in str(error) or 'management lock' in str(error):
            return _result(code='lock_busy', omit_recovery_command=True)
        raise


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description='Finish an existing dev kit restore from its retained forward kit.')
    parser.add_argument('action', choices=('recover', 'boot-resume', 'defer-pod', 'restore-pod'))
    parser.add_argument('--transaction')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    if args.action in ('recover', 'defer-pod', 'restore-pod'):
        if not args.transaction:
            parser.error(f'--transaction is required for {args.action}')
        if _SETTINGS_ERROR is not None:
            lstate, rec = read_record()
            result = _result(rec if lstate == 'good' else None, 'settings_unreadable', omit_recovery_command=True)
        elif args.action == 'recover':
            result = recover(args.transaction)
        elif args.action == 'defer-pod':
            result = defer_pod(args.transaction)
        else:
            result = restore_pod_manual(args.transaction)
    else:
        result = boot_resume()
    if args.json:
        print(json.dumps(result, sort_keys=True))
    else:
        if result.get('summary'):
            print(result['summary'])
        else:
            print(result['status'] + (' ' + result['code'] if result['code'] else ''))
        if result['recovery']:
            print('Next recovery step: ' + result['recovery'])
        if result.get('recovery_command'):
            print('Recovery command: ' + result['recovery_command'])
    if args.action == 'defer-pod':
        return 0 if result['code'] in ('pod_deferred', 'pod_resumed', 'already_deferred') else 1
    if args.action == 'restore-pod':
        return 0 if result['code'] in ('pod_restored', 'already_restored') else 1
    if args.action == 'boot-resume':
        return 0 if (result['code'] in ('boot_resume_disabled', 'no_active_restore')
                     or (result['status'] in ('COMPLETE', 'FAILED_RESTORED') and not result['code'])) else 1
    return 0 if (result['status'] == 'COMPLETE' and not result['code']) else 1


if __name__ == '__main__':
    raise SystemExit(main())
