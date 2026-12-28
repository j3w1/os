"""Dev kit acceptance and exact-prior recovery. Dormant until explicitly enabled.

The journal is intent-before-effect. An exchange always leaves a complete kit at
INSTALLED; after an interruption the two manifest identities determine which side
of the exchange ran. Recovery only moves forward to the recorded prior.
"""
from __future__ import annotations

import contextlib
import ctypes
import fnmatch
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

import om_settings

if __name__ == '__main__':
    om_settings.activate_return_snapshot()

from om_core import (BINDIR, INSTALLED, MANIFEST_FILE, RELEASE_FILE, ROLLBACK, VAR,
                     atomic, fsync_directory, iso_now)

INSTALL_LANE_ENABLED = False
RECORD = VAR / 'release-lane.json'
RETURN_RUNTIME = pathlib.Path('/run/om-release-lane-return')
SYSTEMD_RUNTIME = pathlib.Path('/run/systemd/system')
MAX_RECORD_BYTES = 65536
MAX_DETAIL = 160
MAX_FAILURES = 128
MAX_OBSERVED = 160
MAX_EXCLUDED = 32
MAX_UNITS = 128
MAX_TIMESTAMP = '9999-12-31T23:59:59.999999+00:00'
UNIT_OBSERVATION_TIMEOUT = 10
# Fixed, closed delay exceeds the kit units' largest RestartSec (15 seconds).
UNIT_SETTLE_SECONDS = 16
HOST_LEVELS = ('PASS', 'INFO', 'NOT_TESTED', 'WARN', 'DRIFT', 'FAIL')
NONBLOCKING_HOST_CHECKS = ('https-egress', 'preview:*', 'edge:*')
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
    if record.get('schema') != 1 or not re.fullmatch(r'[0-9a-f]{32}', record.get('transaction_id', '')):
        raise Unreadable('invalid_lane_record')
    if record.get('status') not in SETTLED | {'PREPARE', 'FORWARD', 'ACCEPT', 'RESTORE'}:
        raise Unreadable('invalid_lane_record')
    return record


def load():
    try:
        return _read_record(RECORD)
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def rollback_dependencies(base):
    """Keep exact journal references, including archived recovery records."""
    archives = sorted(base.glob('release-lane-*'))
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
        snapshot, restore = record.get('snapshot'), record.get('restore')
        if snapshot is None and record['status'] == 'COMPLETE' and record.get('restorable') is False and restore is None:
            continue
        if not isinstance(snapshot, str) or snapshot != str(_snapshot(record, base=base)):
            raise Unreadable('unresolved_lane_snapshot')
        if restore is not None or record['status'] == 'RESTORE':
            if not isinstance(restore, dict) or any(
                    restore.get(key) != snapshot for key in ('snapshot_path', 'failed_path', 'runner_path')):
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
    root = pathlib.Path(root)
    if not stat.S_ISDIR(_protected(root).st_mode):
        raise Unreadable('missing_kit')
    manifest = root / MANIFEST_FILE
    _protected(manifest)
    raw = manifest.read_bytes()
    expected = json.loads(raw)
    if not isinstance(expected, dict) or not expected or len(expected) > 8192:
        raise Unreadable('manifest_shape')
    actual = set()
    for path in root.rglob('*'):
        rel = path.relative_to(root)
        # Interpreter caches are not installed source and cannot establish identity.
        if '__pycache__' in rel.parts:
            continue
        info = _protected(path)
        if stat.S_ISDIR(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode):
            raise Unreadable('kit_file_type')
        if path != manifest:
            actual.add(str(rel))
    if actual != set(expected):
        raise Unreadable('manifest_inventory')
    for rel, sha in expected.items():
        p = pathlib.PurePosixPath(rel)
        if p.is_absolute() or '..' in p.parts or str(p) != rel or not HEX.fullmatch(str(sha)):
            raise Unreadable('manifest_entry')
        if digest((root / rel).read_bytes()) != sha:
            raise Unreadable('source_drift')
    if RELEASE_FILE not in expected or 'VERSION' not in expected:
        raise Unreadable('identity_unlisted')
    return claimed_identity(root)


def _host_report():
    argv = [sys.executable, '-I']
    if om_settings._RETURN_SNAPSHOT is not None:
        # This isolated probe starts another interpreter. Bootstrap only the settings
        # reader from the retained runner, then run the installed kit's own checks.
        argv.extend(['-c', 'import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); '
                     'import om_settings; sys.path.pop(0); om_settings.activate_return_snapshot(); '
                     'sys.argv.pop(0); runpy.run_path(sys.argv[0], run_name="__main__")',
                     str(pathlib.Path(__file__).resolve().parent)])
    done = subprocess.run([*argv, str(INSTALLED / 'bin/omctl'), 'host', 'check', '--json', '--full', '--auth'],
                          capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL)
    if done.returncode not in (0, 1, 2) or len(done.stdout) > 1048576:
        raise Unreadable('host_report_unreadable')
    return json.loads(done.stdout)


def baseline(*, hermes_checks=None):
    report = _host_report()
    if not isinstance(report, dict):
        raise Unreadable('host_report_shape')
    rows = report.get('checks')
    if report.get('schema_version') != 2 or not isinstance(rows, list) or not rows or len(rows) > 2048:
        raise Unreadable('host_report_shape')
    levels, unit_details = {}, []
    for row in rows:
        if not isinstance(row, dict):
            raise Unreadable('host_row_shape')
        name, level = row.get('id'), row.get('level')
        if not isinstance(name, str) or not IDENTIFIER.fullmatch(name):
            raise Unreadable('host_check_identity')
        if level not in HOST_LEVELS:
            raise Unreadable('host_check_unknown')
        # Host checks can emit one row per subject under the same id. Observe
        # that check once, retaining its worst level and every failed unit.
        if name not in levels or HOST_LEVELS.index(level) > HOST_LEVELS.index(levels[name]):
            levels[name] = level
        if name == 'failed-units' and level in ('FAIL', 'WARN', 'DRIFT'):
            unit_details.append(row.get('detail'))
    failures, coverage, observed, excluded = set(), set(), set(), {}
    excluded_pass_count = 0
    for name, level in levels.items():
        if any(fnmatch.fnmatchcase(name, pattern) for pattern in NONBLOCKING_HOST_CHECKS):
            if level == 'PASS':
                excluded_pass_count += 1
            else:
                excluded[name] = level
            continue
        observed.add(name)
        if level == 'NOT_TESTED':
            coverage.add(name)
        elif level in ('FAIL', 'WARN', 'DRIFT'):
            if name == 'failed-units':
                for detail in unit_details:
                    if not isinstance(detail, str) or not detail.strip():
                        raise Unreadable('failed_units_unknown')
                    for line in detail.splitlines():
                        words = line.lstrip(' ●*').split()
                        if len(words) < 4 or len(words[0]) > 150 or not UNIT.fullmatch(words[0]) or words[2] != 'failed':
                            raise Unreadable('failed_units_unknown')
                        failures.add('unit:' + words[0])
            else:
                failures.add(name)
    if len(failures | coverage) + len(excluded) > MAX_FAILURES or len(excluded) > MAX_EXCLUDED or len(observed) > MAX_OBSERVED:
        raise Unreadable('baseline_bound')
    try:
        probes = hermes_checks if hermes_checks is not None else _hermes_checks()
    except Exception:
        probes = {}
    health = {}
    for name in ('hermes', 'boundary'):
        try:
            status = probes[name]['status']
        except Exception:
            status = 'unknown'
        health[name] = status if status in ('pass', 'fail', 'unknown') else 'unknown'
    data = {'failing': sorted(failures), 'coverage': sorted(coverage), 'observed': sorted(observed),
            'excluded': excluded, 'excluded_pass_count': excluded_pass_count,
            **health}
    return {**data, 'digest': digest(_json(data)), 'time': iso_now().isoformat()}


def _check(status, reason):
    return {'status': status, 'detail': reason[:MAX_DETAIL]}


def _hermes_checks():
    import om_hermes as hermes
    import om_hermes_update as update
    import om_hermes_paths as paths
    checks = {}
    try:
        target = update.pointer(paths.CURRENT)
        if target is None:
            raise Unreadable('hermes_target_unknown')
        try:
            result = update.wait_healthy(target)
            status = {'PASS': 'pass', 'FAIL': 'fail'}.get(result.get('server'), 'unknown') if isinstance(result, dict) else 'unknown'
        except ValueError:
            status = 'fail' if update.running().get('state') in ('inactive', 'failed') else 'unknown'
        checks['hermes'] = _check(status, 'hermes_' + status)
    except Exception:
        checks['hermes'] = _check('unknown', 'hermes_unreadable')
    try:
        level, _ = hermes.boundary_state()
        status = {'PASS': 'pass', 'FAIL': 'fail'}.get(level, 'unknown')
        checks['boundary'] = _check(status, 'boundary_' + status)
    except Exception:
        checks['boundary'] = _check('unknown', 'boundary_unreadable')
    return checks


def acceptance(record):
    checks = {}
    try:
        checks.update(_hermes_checks())
    except Exception:
        checks.update(hermes=_check('unknown', 'hermes_unreadable'),
                      boundary=_check('unknown', 'boundary_unreadable'))
    try:
        import om_kit
        failures, partial = om_kit.integrity(INSTALLED)
        checks['integrity'] = _check('unknown' if partial else 'fail' if failures else 'pass', 'installed_integrity')
    except Exception:
        checks['integrity'] = _check('unknown', 'integrity_unreadable')
    try:
        was = record['baseline']
        data = {key: was[key] for key in ('failing', 'coverage', 'observed', 'excluded', 'excluded_pass_count', 'hermes')}
        # Earlier journals have no boundary baseline; its failure stays unknown.
        if 'boundary' in was:
            data['boundary'] = was['boundary']
        if digest(_json(data)) != was['digest']:
            raise Unreadable('baseline_digest')
        now = baseline(hermes_checks=checks)
        unknown = ((set(now['coverage']) - set(was['coverage']))
                   | (set(now['failing']) & set(was['coverage']))
                   | (set(was['observed']) - set(now['observed'])))
        if 'failed-units' in was['coverage']:
            unknown.update(name for name in now['failing'] if name.startswith('unit:'))
        new = set(now['failing']) - set(was['failing'])
        unknown.update(name for name in new
                       if ('failed-units' if name.startswith('unit:') else name) not in was['observed'])
        status = 'unknown' if unknown else 'fail' if new else 'pass'
        checks['host'] = {**_check(status, 'host_' + status), 'excluded': now['excluded'],
                          'excluded_pass_count': now['excluded_pass_count'],
                          'coverage_count': len(now['coverage'])}
    except Exception:
        checks['host'] = _check('unknown', 'host_unreadable')
    was = record.get('baseline')
    for name in ('hermes', 'boundary'):
        if checks.get(name, {}).get('status') == 'fail' and (not isinstance(was, dict) or was.get(name) != 'pass'):
            checks[name] = _check('unknown', name + '_baseline_unhealthy')
    return checks


def _run_acceptance(record):
    names = ('integrity', 'host', 'hermes', 'boundary')
    try:
        checks = acceptance(record)
    except Exception:
        checks = {}
    return {name: checks[name] if isinstance(checks, dict) and isinstance(checks.get(name), dict)
            and checks[name].get('status') in ('pass', 'fail', 'unknown')
            else _check('unknown', name + '_unreadable') for name in names}


def _finish(record, status, reason):
    record.update(status=status, reason=reason[:MAX_DETAIL], completed_at=iso_now().isoformat())
    save(record)
    return _result(record, reason)


def _result(record=None, code='', recovery=None):
    if record is not None:
        record = record.copy()
        record.pop('settings_snapshot', None)
    restore = record.get('restore') if record else None
    return {'schema': 1, 'transaction_id': record.get('transaction_id') if record else None,
            'status': record.get('status') if record else 'HOLD', 'code': code,
            'reason': record.get('reason', '') if record else code,
            'recovery': recovery, 'record': record,
            'recovery_command': restore.get('recovery_command') if isinstance(restore, dict) else None}


def _hold(record, reason):
    _finish(record, 'HOLD', reason)
    raise LaneHold(reason)


def _archive_previous():
    if not RECORD.exists():
        return
    previous = load()
    if previous is None:
        raise LaneHold('previous_lane_unsettled')
    if previous['status'] in ('PREPARE', 'FORWARD', 'ACCEPT'):
        try:
            _transaction(previous)
        except Exception:
            _finish(previous, 'HOLD', 'transaction_unknown')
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


def check_previous():
    # Run before a new release record replaces the previous transaction's status.
    if INSTALL_LANE_ENABLED:
        _archive_previous()


def _check_reserve():
    # Maximum JSON escaping for every detail, without optional host identities.
    checks = {name: _check('unknown', chr(0x10000) * MAX_DETAIL)
              for name in ('integrity', 'host', 'hermes', 'boundary')}
    checks['host']['summary_omitted'] = True
    return checks


def _settlement_size(record, **fields):
    projected = dict(record, **fields)
    projected.update(status='FAILED_RESTORED', reason='x' * MAX_DETAIL,
                     completed_at=MAX_TIMESTAMP, updated_at=MAX_TIMESTAMP)
    return len(_json(projected)) + 1


def _forward_size(record):
    # claimed_identity bounds the version and fixes the three digest lengths.
    # Reserve a full filename and both branches of bind, including a missing prior.
    return _settlement_size(record, candidate=dict(record['prior'], version='x' * 80),
                            snapshot=str(ROLLBACK / ('kit-' + '9' * 251)),
                            snapshot_manifest_sha256='f' * 64, restorable=False,
                            snapshot_reason='no_retained_prior', checks=_check_reserve())


def prepare(tx):
    """Called only under today's apply lock, before any forward source effect."""
    if not INSTALL_LANE_ENABLED:
        raise LaneHold('lane_disabled')
    _archive_previous()
    record = {'schema': 1, 'transaction_id': tx.id, 'status': 'PREPARE', 'phase': 'PREPARE',
              'prior': None, 'candidate': None, 'snapshot': None, 'baseline': None,
              'checks': {}, 'reason': '', 'restore': None}
    try:
        record['unit_baseline'] = _prepare_units()
        record['settings_snapshot'] = om_settings.core_snapshot()
    except Unreadable as error:
        _hold(record, str(error))
    try:
        record['prior'] = identity(INSTALLED)
    except (OSError, ValueError, TypeError, KeyError):
        _hold(record, 'prior_snapshot_unverifiable')
    try:
        record['baseline'] = baseline()
    except Exception:
        _hold(record, 'baseline_unreadable')
    try:
        # Capture names, not mtimes: only a path created by this promotion may bind.
        before = {str(p) for p in ROLLBACK.glob('kit-*')}
    except OSError:
        _hold(record, 'prior_snapshot_missing')
    if _forward_size(record) > MAX_RECORD_BYTES:
        record.pop('unit_baseline', None)
        record.pop('settings_snapshot', None)
        _hold(record, 'lane_record_bound')
    record.update(status='FORWARD', phase='FORWARD')
    save(record)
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


def _kit_backed_units(record=None):
    import om_release
    # The plan uses the installer's own document renderers and unit inventory.
    # No unit-name list is copied here. A new rendered unit is covered automatically.
    try:
        documents = om_release.generated_documents('dev')
    except Exception:
        # Observed states omit templates and cannot bound newly loaded instances.
        before = (record or {}).get('unit_baseline')
        inventory = before.get('inventory') if isinstance(before, dict) else None
        if (not isinstance(inventory, list) or not inventory or len(inventory) > MAX_UNITS
                or any(not _unit_name_valid(unit, template=True) for unit in inventory)):
            raise Unreadable('unit_inventory_unreadable') from None
        return set(inventory)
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
        inventory = _kit_backed_units()
        units = _observed_units(inventory)
        states = {unit: _active_state(unit) for unit in units}
    except Exception:
        raise Unreadable('unit_state_unreadable') from None
    return {'boot_id': boot_id, 'monotonic_us': start, 'inventory': sorted(inventory), 'states': states}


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
    library = ctypes.CDLL(None, use_errno=True)
    try:
        rename = library.renameat2
    except AttributeError:
        raise OSError('atomic_exchange_unavailable') from None
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    if rename(-100, os.fsencode(left), -100, os.fsencode(right), 2):
        raise OSError(ctypes.get_errno(), 'atomic_exchange_refused')


def _checkpoint(record, step):
    record['restore']['step'] = step
    save(record)


def _inode(path):
    info = path.stat()
    return [info.st_dev, info.st_ino]


def recovery_step(record):
    """Observe which side of the single exchange ran, including its journal gap."""
    restore, snapshot = record['restore'], _snapshot(record)
    if restore['failed_path'] != str(snapshot) or restore['runner_path'] != str(snapshot):
        raise Unreadable('recovery_paths')
    if _inode(INSTALLED) == restore['candidate_inode'] and claimed_identity(INSTALLED) == record['candidate'] and \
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


def _runtime_file(path, text, *, create=True, alternate=None):
    """Publish under a protected runtime directory, allowing an interrupted retry."""
    if create:
        try:
            path.parent.mkdir(mode=0o755)
        except FileExistsError:
            pass
        else:
            path.parent.chmod(0o755)
    info = _protected(path.parent)
    if not stat.S_ISDIR(info.st_mode) or (path.parent == RETURN_RUNTIME and stat.S_IMODE(info.st_mode) != 0o755):
        raise Unreadable('unsafe_return_directory')
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        if not create:
            return
        # atomic uses an exclusive mkstemp (O_NOFOLLOW) and replaces by rename.
        atomic(path, text, 0o644)
        return
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != ROOT_UID or stat.S_IMODE(info.st_mode) != 0o644:
            raise Unreadable('unsafe_return_file')
        existing = stream.read(om_settings.MAX_BYTES + 1)
        if existing != text.encode():
            # A repair during an interruption can change which mount layout is needed.
            if alternate is None or existing != alternate().encode():
                raise Unreadable('unsafe_return_file')
            if create:
                atomic(path, text, 0o644)


def _reload_units():
    subprocess.run(['systemctl', 'daemon-reload'], check=True, timeout=UNIT_OBSERVATION_TIMEOUT,
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _return_dropin(source, overlay):
    lines = ['[Service]']
    if overlay:
        # A file bind cannot cover a directory, and a symlink must never redirect it.
        # Give the unit fresh mount points and retain its other configuration read-only.
        lines.append('TemporaryFileSystem=/etc/om:ro')
        try:
            siblings = sorted(om_settings.SETTINGS_PATH.parent.iterdir())
        except FileNotFoundError:
            siblings = []
        for child in siblings:
            if child.name == 'settings.toml' or not re.fullmatch(r'[A-Za-z0-9_.@-]+', child.name):
                continue
            mode = child.lstat().st_mode
            if stat.S_ISREG(mode) or stat.S_ISDIR(mode):
                path = f'/etc/om/{child.name}'
                lines.append(f'BindReadOnlyPaths={path}:{path}')
    lines.append(f'BindReadOnlyPaths={source}:/etc/om/settings.toml')
    return '\n'.join(lines) + '\n'


@contextlib.contextmanager
def _unit_return_settings(record):
    """Bind the prior settings only for the recorded restarts and their health checks."""
    source = RETURN_RUNTIME / (record['transaction_id'] + '.toml')
    active = om_settings._RETURN_SNAPSHOT is not None
    if not active and not source.exists():
        yield
        return
    if not stat.S_ISDIR(_protected(SYSTEMD_RUNTIME).st_mode):
        raise Unreadable('unsafe_return_directory')
    try:
        mode = os.lstat(om_settings.SETTINGS_PATH).st_mode
    except FileNotFoundError:
        # Keep systemd's creation of the missing mount point off the host filesystem.
        overlay = True
    else:
        overlay = stat.S_ISDIR(mode) or stat.S_ISLNK(mode)
    directive = _return_dropin(source, overlay)
    with contextlib.ExitStack() as cleanup:
        if active:
            _runtime_file(source, om_settings.render_return_settings(record.get('settings_snapshot')))
        else:
            # Settings were repaired during an interruption. Retire only our own binds.
            if not stat.S_ISDIR(_protected(RETURN_RUNTIME).st_mode) or not stat.S_ISREG(_protected(source).st_mode):
                raise Unreadable('unsafe_return_file')
        cleanup.callback(source.unlink, missing_ok=True)
        cleanup.callback(_reload_units)
        for unit in record['restore']['units']:
            path = SYSTEMD_RUNTIME / (unit + '.d') / '90-om-lane-return.conf'
            if not active and not path.exists():
                continue
            _runtime_file(path, directive, create=active, alternate=lambda: _return_dropin(source, not overlay))
            cleanup.callback(path.unlink, missing_ok=True)
        if active:
            _reload_units()
        else:
            cleanup.close()
        yield


def _restart_units(record):
    """Use only the forward intent's inventory, never render from the restored kit."""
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
    _checkpoint(record, 'units')
    with _unit_return_settings(record):
        _restart_and_observe(record, units, progress)


def _restart_and_observe(record, units, progress):
    import om_release
    observations = record['restore'].setdefault('unit_observations', {})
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


def _finish_restored(record, *, observed=False):
    """Post-exchange only: aliases, units, re-acceptance; never a kit move."""
    try:
        if not observed and recovery_step(record) != 'restored_unaccepted':
            raise Unreadable('restored_identity')
        record['restore']['state'] = 'restored_unaccepted'
        _checkpoint(record, 'aliases')
        _aliases(record)
        _restart_units(record)
        _checkpoint(record, 'reaccept')
        checks = _run_acceptance(record)
        record['restore']['checks'] = _restored_checks(record, checks)
        if any(c['status'] != 'pass' for c in checks.values()):
            return _finish(record, 'FAILED', 'restore_failed')
        return _finish(record, 'FAILED_RESTORED', '')
    except Exception:
        return _finish(record, 'FAILED', 'restore_failed')


def restore(record):
    """Existing intent only. Post-exchange work belongs to a fresh retained runner."""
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
        record['restore']['state'] = 'restored_unaccepted'
        _checkpoint(record, 'handoff')
        return _result(record, recovery='restored_unaccepted')
    except Exception:
        return _finish(record, 'FAILED', 'restore_failed')


def _resume_from_runner(record, *, json_output=False):
    # Called only after the parent releases the transaction lock. exec replaces
    # its cached modules and sys.path with the retained forward kit's own entry.
    script = _snapshot(record) / 'lib/om_release_lane.py'
    argv = [sys.executable, '-I', str(script), 'recover', '--transaction', record['transaction_id']]
    if json_output:
        argv.append('--json')
    try:
        os.execv(sys.executable, argv)
    except OSError:
        return _result(record, 'recovery_runner_unreadable', recovery='restored_unaccepted')
    raise RuntimeError('recovery_exec_returned')


def _restore_projection(record, checks):
    projected = json.loads(_json(record))
    restore = projected['restore']
    restore['unit_progress'] = dict.fromkeys(restore['units'], 'running')
    restore['unit_observations'] = dict.fromkeys(restore['units'], ['active', 'running', 10**20 - 1, 10**20 - 1])
    restore['checks'] = checks
    projected.update(status='FAILED_RESTORED', reason='restore_failed', completed_at=MAX_TIMESTAMP,
                     updated_at=MAX_TIMESTAMP)
    return len(_json(projected)) + 1


def _restore_record_bound(record):
    """Every progress entry and a bounded verdict report must fit before exchange."""
    if _restore_projection(record, _check_reserve()) > MAX_RECORD_BYTES:
        raise Unreadable('lane_record_bound')


def _restored_checks(record, checks):
    if _restore_projection(record, checks) <= MAX_RECORD_BYTES:
        return checks
    return _compact_checks(checks)


def _compact_checks(checks):
    compact = {name: _check(check['status'], check['detail']) for name, check in checks.items()}
    compact['host']['summary_omitted'] = True
    return compact


def _accept(record):
    record.update(status='ACCEPT', phase='ACCEPT')
    save(record)
    checks = _run_acceptance(record)
    record['checks'] = checks if _settlement_size(record, checks=checks) <= MAX_RECORD_BYTES else _compact_checks(checks)
    if any(c['status'] == 'unknown' for c in checks.values()):
        return _finish(record, 'HOLD', 'acceptance_unknown')
    if all(c['status'] == 'pass' for c in checks.values()):
        return _finish(record, 'COMPLETE', '')
    tx = _transaction(record)
    try:
        # A normal acceptance still requires the forward kit's current inventory.
        inventory = _kit_backed_units(record) if om_settings._RETURN_SNAPSHOT is not None else _kit_backed_units()
        restarted = _restarted_kit_units(tx, inventory)
    except Unreadable as error:
        return _finish(record, 'HOLD', str(error))
    except Exception:
        return _finish(record, 'HOLD', 'irreversible_effect:units')
    irreversible = _irreversible(tx, restarted_units=restarted)
    if irreversible:
        return _finish(record, 'HOLD', 'irreversible_effect:' + irreversible)
    if not record.get('restorable', bool(record.get('snapshot'))):
        return _finish(record, 'HOLD', 'no_retained_prior')
    if not INSTALL_LANE_ENABLED:
        return _result(record, 'lane_disabled')
    try:
        units, left_as_before = _restore_units(record, inventory, restarted)
    except Unreadable as error:
        return _finish(record, 'HOLD', str(error))
    except Exception:
        return _finish(record, 'HOLD', 'irreversible_effect:units')
    record.update(status='RESTORE', phase='RESTORE', restore={
        'state': 'restore_intent_recorded', 'step': 'exchange', 'installed_path': str(INSTALLED),
        'snapshot_path': record['snapshot'], 'failed_path': record['snapshot'],
        'runner_path': record['snapshot'],
        'runner_manifest_sha256': record['candidate']['manifest_sha256'],
        'recovery_command': 'sudo python3 -I ' + str(_snapshot(record) / 'lib/om_release_lane.py')
                            + ' recover --transaction ' + record['transaction_id'],
        'prior_inode': [_snapshot(record).stat().st_dev, _snapshot(record).stat().st_ino],
        'candidate_inode': [INSTALLED.stat().st_dev, INSTALLED.stat().st_ino],
        'prior_manifest_sha256': record['prior']['manifest_sha256'],
        'failed_manifest_sha256': record['candidate']['manifest_sha256'], 'checks': {},
        'units': units, 'left_as_before': left_as_before, 'unit_progress': {}})
    try:
        _restore_record_bound(record)
    except Unreadable:
        record['restore'] = None
        return _finish(record, 'HOLD', 'lane_record_bound')
    save(record)
    return restore(record)


def _accept_locked(action):
    record = load()
    if record is None:
        return _result(code='transaction_unknown')
    if record['status'] in SETTLED:
        return _result(record, 'already_settled')
    try:
        tx = _transaction(record)
    except Exception:
        if action == 'apply' and record['status'] in ('PREPARE', 'FORWARD', 'ACCEPT'):
            return _finish(record, 'HOLD', 'transaction_unknown')
        return _result(record, 'transaction_unknown')
    if record['status'] == 'RESTORE':
        try:
            step = recovery_step(record)
        except Unreadable:
            return (_result(record, 'restore_failed') if action == 'plan'
                    else _finish(record, 'FAILED', 'restore_failed'))
        except Exception:
            return _result(record, 'restore_state_unreadable')
        return _result(record, recovery=step) if action == 'plan' else restore(record)
    try:
        installed = claimed_identity(INSTALLED)
        if installed != record['candidate'] or installed['version'] != tx.to_version or \
                not installed['commit'].startswith(tx.source_sha or '!'):
            raise Unreadable('identity_mismatch')
    except Exception:
        return (_result(record, 'identity_mismatch') if action == 'plan'
                else _finish(record, 'HOLD', 'identity_mismatch'))
    if record.get('restorable', bool(record.get('snapshot'))):
        try:
            if identity(_snapshot(record)) != record['prior'] or \
                    record['snapshot_manifest_sha256'] != record['prior']['manifest_sha256']:
                raise Unreadable('prior_snapshot_missing')
        except Exception:
            return (_result(record, 'prior_snapshot_missing') if action == 'plan'
                    else _finish(record, 'HOLD', 'prior_snapshot_missing'))
    if action == 'plan':
        return _result(record, recovery='accept')
    result = _accept(record)
    if result['status'] == 'COMPLETE':
        import om_release
        om_release.record_rollback_retention(tx, INSTALLED, ROLLBACK)
    return result


@contextlib.contextmanager
def _return_settings():
    activated = om_settings.activate_return_snapshot(RECORD)
    try:
        yield
    finally:
        if activated:
            om_settings.clear_return_snapshot()


def _require_return_host(record):
    from om_core import HOSTS, require_host
    snapshot = (record or {}).get('settings_snapshot')
    if snapshot is None:
        return require_host(HOSTS['dev'])
    try:
        require_host(snapshot['machine_name'])
    except ValueError:
        raise ValueError('Current host does not match the recorded machine_name for this return.') from None


def accept(action, *, json_output=False):
    """Read/act under the existing lock, then hand recovery to one code base."""
    if os.geteuid() != 0:
        return _result(code='record_requires_root')
    if action == 'apply' and not INSTALL_LANE_ENABLED:
        previous = load()
        if previous is None or previous['status'] not in SETTLED | {'RESTORE'}:
            return _result(code='lane_disabled')
    with _return_settings():
        import om_release
        if action == 'apply':
            _require_return_host(load())
        try:
            with om_release.transaction_lock('dev'):
                result = _accept_locked(action)
        except (BlockingIOError, ValueError) as error:
            if isinstance(error, BlockingIOError) or 'Another operation' in str(error) or 'management lock' in str(error):
                return _result(code='lock_busy')
            raise
    if action == 'apply' and result['recovery'] == 'restored_unaccepted':
        return _resume_from_runner(result['record'], json_output=json_output)
    return result



def _runner_record(transaction, kit):
    record = load()
    if record is None:
        return None, 'recovery_record_unreadable'
    if record['transaction_id'] != transaction:
        return record, 'recovery_transaction_mismatch'
    restore = record.get('restore') or {}
    if not isinstance(restore, dict):
        return record, 'recovery_state_unreadable'
    if str(kit) != restore.get('runner_path'):
        return record, 'recovery_runner_path_mismatch'
    return record, ''


def recover(transaction, kit=None):
    """The retained runner finishes only an observably post-exchange journal."""
    if os.geteuid() != 0:
        return _result(code='recovery_root_required')
    with _return_settings():
        return _recover(transaction, kit)


def _recover(transaction, kit):
    kit = pathlib.Path(__file__).resolve().parents[1] if kit is None else pathlib.Path(kit)
    record, code = _runner_record(transaction, kit)
    if code:
        return _result(record, code)
    if record['status'] in SETTLED:
        return _result(record, 'already_settled')
    if record['status'] != 'RESTORE':
        return _result(record, 'recovery_state_invalid')
    try:
        if recovery_step(record) != 'restored_unaccepted':
            return _result(record, 'recovery_state_invalid')
    except Exception:
        return _result(record, 'recovery_state_unreadable')
    # Observation errors are retryable, not proof of a runner mismatch.
    try:
        expected = record['restore']['runner_manifest_sha256']
        if not HEX.fullmatch(expected):
            return _result(record, 'recovery_runner_unreadable')
        mismatch = digest((kit / MANIFEST_FILE).read_bytes()) != expected
        if not mismatch:
            mismatch = identity(kit) != record['candidate']
    except Unreadable:
        mismatch = True
    except Exception:
        return _result(record, 'recovery_runner_unreadable')
    import om_release
    _require_return_host(record)
    try:
        with om_release.transaction_lock('dev'):
            current, code = _runner_record(transaction, kit)
            if code:
                return _result(current, code)
            if current['status'] in SETTLED:
                return _result(current, 'already_settled')
            if current != record:
                return _result(current, 'recovery_state_invalid')
            try:
                if recovery_step(current) != 'restored_unaccepted':
                    return _result(current, 'recovery_state_invalid')
            except Exception:
                return _result(current, 'recovery_state_unreadable')
            if mismatch:
                return _finish(current, 'FAILED', 'recovery_runner_unverified')
            try:
                _transaction(current)
            except Exception:
                return _result(current, 'transaction_unknown')
            return _finish_restored(current, observed=True)
    except (BlockingIOError, ValueError) as error:
        if isinstance(error, BlockingIOError) or 'Another operation' in str(error) or 'management lock' in str(error):
            return _result(code='lock_busy')
        raise


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description='Finish an existing dev kit restore from its retained forward kit.')
    parser.add_argument('action', choices=('recover',))
    parser.add_argument('--transaction', required=True)
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    result = recover(args.transaction)
    if args.json:
        print(json.dumps(result, sort_keys=True))
    else:
        print(result['status'] + (' ' + result['code'] if result['code'] else ''))
        if result['recovery']:
            print('Next recovery step: ' + result['recovery'])
        if result.get('recovery_command'):
            print('Recovery command: ' + result['recovery_command'])
    return 0 if result['status'] == 'COMPLETE' else 1


if __name__ == '__main__':
    raise SystemExit(main())
