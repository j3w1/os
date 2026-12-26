"""Local delivery admission readings and the bounded refusal journal."""
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import math
import os
import pathlib
import re
import secrets
import stat
import time

GIB = 1024 ** 3
MEMINFO = pathlib.Path('/proc/meminfo')
HOST_PRESSURE = pathlib.Path('/proc/pressure')
CGROUPS = pathlib.Path('/sys/fs/cgroup')
WORKLOAD_SLICE = CGROUPS / 'ce.slice/ce-workloads.slice'
BRAKED_PERCENT = 95           # of its own memory.high, from where the kernel may be braking a slice
JOURNAL = 'delivery-refusals.json'
JOURNAL_LIMIT = 128
JOURNAL_BYTES = 128 * 1024
WEEKLY_COUNTERS = 'delivery-weekly-counters.json'
WEEKLY_SCHEMA = 'ce-delivery-weekly-counters/v1'
WEEKLY_MAX_WEEKS = 12
WEEKLY_COUNTERS_BYTES = 64 * 1024
WEEKLY_REASON_LIMIT = 32
WEEKLY_COVERAGE_GAP_SECONDS = 3600
WEEK_KEY_RE = re.compile(r'[0-9]{4}-W(?:0[1-9]|[1-4][0-9]|5[0-3])\Z')
CHINA_TZ = dt.timezone(dt.timedelta(hours=8))
TURN_PATH = pathlib.Path('/run/ce-admin/om/delivery-turns.json')
TURN_HISTORY = 64
CALIBRATION = 'pressure-calibration.json'
CALIBRATION_BYTES = 8192
PRESSURE_STATE = 'delivery-pressure.json'
# Two intervals at the maximum regular ce-monitor.timer cadence.
PRESSURE_SAMPLE_MAX_GAP = 2 * (270 + 60)
_PSI_CODE = re.compile(r'pressure_(host|workload)_(memory_(some|full)|io_full)\Z')


def _read_private_json(target, *, limit, owner_uid=None, mode_mask=0o077, dir_fd=None,
                       require_single_link=True, unsafe_error='Unsafe state file', size_error=None):
    """Read one bounded regular JSON file without following symlinks."""
    kwargs = {'dir_fd': dir_fd} if dir_fd is not None else {}
    fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, **kwargs)
    with os.fdopen(fd, 'rb') as stream:
        meta = os.fstat(stream.fileno())
        if (not stat.S_ISREG(meta.st_mode)
                or (owner_uid is not None and meta.st_uid != owner_uid)
                or (meta.st_mode & mode_mask)
                or (require_single_link and meta.st_nlink != 1)):
            raise ValueError(unsafe_error)
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        if size_error is not None:
            raise ValueError(size_error)
        return None
    return json.loads(raw)


def _bump_bounded_reason(by_reason, reason, delta, *, round_digits=None):
    zero = 0.0 if round_digits is not None else 0
    if reason in by_reason:
        key = reason
    else:
        cap = WEEKLY_REASON_LIMIT if 'other' in by_reason else WEEKLY_REASON_LIMIT - 1
        if len(by_reason) < cap:
            key = reason
        else:
            key = 'other'
            target_len = WEEKLY_REASON_LIMIT if 'other' in by_reason else WEEKLY_REASON_LIMIT - 1
            while len(by_reason) > target_len:
                candidates = [(v, k) for k, v in by_reason.items() if k != 'other']
                if not candidates:
                    break
                _, victim = min(candidates, key=lambda pair: (pair[0], pair[1]))
                moved = by_reason.pop(victim)
                folded = by_reason.get('other', zero) + moved
                by_reason['other'] = round(folded, round_digits) if round_digits is not None else folded
                target_len = WEEKLY_REASON_LIMIT
    total = by_reason.get(key, zero) + delta
    by_reason[key] = round(total, round_digits) if round_digits is not None else total


def read_turn_history(path, *, owner_uid=0):
    try:
        sample = _read_private_json(
            path, limit=8192, owner_uid=owner_uid, mode_mask=0o022,
            require_single_link=False, unsafe_error='Unsafe delivery turn history',
        )
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(sample, dict) or not isinstance(sample.get('boot_id'), str) or not sample['boot_id']:
        return None
    turns = sample.get('turns')
    if not isinstance(turns, list) or len(turns) > TURN_HISTORY or any(type(turn) is not int or turn < 0 for turn in turns):
        return None
    return sample


def read_confirmed_turn(window):
    """Find a root-published Watch turn in the same-boot runner window."""
    if not isinstance(window, dict):
        return None
    boot, start, finish = (window.get(key) for key in ('boot_id', 'started_ns', 'finished_ns'))
    if not isinstance(boot, str) or not boot or type(start) is not int or type(finish) is not int or not 0 <= start < finish:
        return None
    sample = read_turn_history(TURN_PATH)
    if sample is None or sample['boot_id'] != boot:
        return None
    return next((turn for turn in sample['turns'] if start <= turn <= finish), None)


def _read_kernel(path, limit):
    with path.open('rb') as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('Kernel reading exceeds its size limit')
    return raw


def read_memory(meminfo=None, workload_slice=None):
    """Return available host bytes and finite workload headroom, when applicable."""
    meminfo = MEMINFO if meminfo is None else meminfo
    workload_slice = WORKLOAD_SLICE if workload_slice is None else workload_slice
    entries = [line for line in _read_kernel(meminfo, 16384).splitlines() if line.startswith(b'MemAvailable:')]
    match = re.fullmatch(rb'MemAvailable:[ \t]+([0-9]{1,16})[ \t]+kB', entries[0]) if len(entries) == 1 else None
    if match is None:
        raise ValueError('Expected one MemAvailable reading in kB')
    available = int(match[1]) * 1024
    try:
        high = _read_kernel(workload_slice / 'memory.high', 64).strip()
    except FileNotFoundError:
        # A stopped slice has no workload to reserve headroom for. A present slice needs valid counters.
        try:
            workload_slice.stat()
        except FileNotFoundError:
            return available, None
        raise
    if high == b'max':
        return available, None
    current = _read_kernel(workload_slice / 'memory.current', 64).strip()
    if any(re.fullmatch(rb'[0-9]{1,20}', value) is None for value in (high, current)):
        raise ValueError('Invalid workload memory counter')
    stat_entries = [line for line in _read_kernel(workload_slice / 'memory.stat', 16384).splitlines()
                    if line.startswith(b'inactive_file ')]
    stat_match = re.fullmatch(rb'inactive_file ([0-9]{1,20})', stat_entries[0]) if len(stat_entries) == 1 else None
    if stat_match is None:
        raise ValueError('Expected one inactive_file reading in memory.stat')
    current_bytes = int(current)
    reclaimable = min(int(stat_match[1]), current_bytes)
    return available, int(high) - (current_bytes - reclaimable)


def read_pressure():
    """Sample host and workload PSI. Unreadable measurements remain explicitly unavailable.

    Stalls that come only from a slice braked by its own limit do not count as host memory pressure: a new
    coordinator does not touch that memory (#1281). `braked` then names the slice and keeps the plain figure."""
    sample = {
        'host': {resource: _pressure_avg10(HOST_PRESSURE / resource) for resource in ('memory', 'io')},
        'workload': {resource: _pressure_avg10(WORKLOAD_SLICE / (resource + '.pressure'))
                     for resource in ('memory', 'io')},
    }
    try:
        braked, others = _braked_slices()
    except (OSError, ValueError):
        return sample
    if braked and others and sample['host']['memory'] is not None:
        sample['braked'] = {'slices': braked, 'host_memory': sample['host']['memory']}
        sample['host']['memory'] = {kind: max(row[kind] for row in others) for kind in ('some', 'full')}
    return sample


def _braked_slices():
    """The slices the kernel brakes at their own memory.high, and the memory PSI of every other control group.

    When the whole host is short of memory the other groups stall too. Kernel threads belong to none of them."""
    groups = [path for root in (CGROUPS, WORKLOAD_SLICE.parent) for path in sorted(root.iterdir())
              if path.is_dir() and path != WORKLOAD_SLICE.parent]
    braked, others = [], []
    for path in groups:
        pressure = _pressure_avg10(path / 'memory.pressure')
        if pressure is None:
            raise ValueError('Unreadable memory pressure of a control group')
        high, current = (_read_kernel(path / name, 64).strip() for name in ('memory.high', 'memory.current'))
        if not current.isdigit() or not (high.isdigit() or high == b'max'):
            raise ValueError('Invalid control group memory counter')
        if (path.suffix == '.slice' and path != WORKLOAD_SLICE and high != b'max' and pressure['some'] > 0
                and int(current) * 100 >= int(high) * BRAKED_PERCENT):
            braked.append(path.name)
        else:
            others.append(pressure)
    return braked, others


def _pressure_avg10(path):
    try:
        raw = _read_kernel(path, 4096)
    except (OSError, ValueError):
        return None
    samples = {}
    for line in raw.splitlines():
        match = re.match(rb'(some|full) avg10=([0-9]{1,3}(?:\.[0-9]{1,6})?) ', line)
        if match is None or match[1] in samples or float(match[2]) > 100:
            return None
        samples[match[1]] = float(match[2])
    return {kind.decode('ascii'): value for kind, value in samples.items()} if samples.keys() == {b'some', b'full'} else None


def complete_pressure(sample):
    """Require both PSI counters for both resources at host and workload scope."""
    if not isinstance(sample, dict):
        return False
    for scope in ('host', 'workload'):
        reading = sample.get(scope)
        if not isinstance(reading, dict):
            return False
        for resource in ('memory', 'io'):
            counters = reading.get(resource)
            if not isinstance(counters, dict):
                return False
            for kind in ('some', 'full'):
                value = counters.get(kind)
                if type(value) not in (int, float) or not 0 <= value <= 100:
                    return False
    return True


def _ordinary_gate(receipt, policy, host):
    if receipt.get('schema') != 'ce-train-timing/v1' or receipt.get('mode') != 'gate' or receipt.get('live') is not False:
        return None
    gate = receipt.get('gate')
    if not isinstance(gate, dict):
        return None
    mix, wall = gate.get('test_mix'), gate.get('runner_seconds')
    if (gate.get('host') != host or gate.get('policy_version') != policy['policy_version']
            or gate.get('jobs') != policy['train_gate_jobs']
            or gate.get('chromium_jobs') != policy['train_chromium_jobs']
            or gate.get('outcome') not in ('passed', 'failed')
            or not isinstance(mix, str) or re.fullmatch(r'[0-9a-f]{64}', mix) is None
            or type(wall) not in (int, float) or not math.isfinite(wall) or not 0 < wall <= 7 * 86400):
        return None
    return gate


def calibration_observation(receipt, policy, host):
    """Classify a retained gate receipt."""
    gate = _ordinary_gate(receipt, policy, host)
    pressure = receipt.get('pressure')
    if (gate is None or not isinstance(pressure, dict)
            or not all(complete_pressure(pressure.get(phase)) for phase in ('start', 'finish'))):
        return None
    overlap = gate.get('concurrent_work')
    report = receipt.get('test_report')
    window = report.get('execution_window') if isinstance(report, dict) else None
    if (not isinstance(overlap, dict) or overlap.get('source') != 'confirmed_coordinator_turn'
            or not isinstance(window, dict)):
        return False
    boot, start, finish = (window.get(key) for key in ('boot_id', 'started_ns', 'finished_ns'))
    turn = overlap.get('observed_ns')
    return (isinstance(boot, str) and bool(boot) and all(type(t) is int for t in (start, finish, turn))
            and 0 <= start < finish and start <= turn <= finish)


def read_calibration(path, *, owner_uid, host, policy):
    """Read the gate writer's bounded local calibration record."""
    empty = {'schema': 'ce-delivery-calibration/v1', 'host': host,
             'policy_version': policy['policy_version'], 'complete_gates': 0,
             'concurrent_gates': 0, 'counted_attempts': []}
    try:
        row = _read_private_json(
            path, limit=CALIBRATION_BYTES, owner_uid=owner_uid, unsafe_error='Unsafe pressure calibration record',
        )
    except FileNotFoundError:
        return empty
    if (not isinstance(row, dict) or row.get('schema') != empty['schema'] or row.get('host') != host
            or type(row.get('policy_version')) is not int
            or any(type(row.get(key)) is not int or row[key] < 0
                   for key in ('complete_gates', 'concurrent_gates'))):
        raise ValueError('Invalid pressure calibration record')
    if row['policy_version'] != policy['policy_version']:
        return empty
    attempts = row.get('counted_attempts')
    if (row['complete_gates'] > policy['pressure_calibration_gates']
            or row['concurrent_gates'] > min(row['complete_gates'], policy['pressure_concurrent_gates'])
            or not isinstance(attempts, list)
            or not row['complete_gates'] <= len(attempts) <= row['complete_gates'] + row['concurrent_gates']
            or any(not _attempt_id(attempt) for attempt in attempts) or len(set(attempts)) != len(attempts)):
        raise ValueError('Invalid pressure calibration counts')
    return row


def _attempt_id(value):
    return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{32}', value) is not None


def record_calibration(row, receipt, policy, host):
    """Count a newly retained receipt once, stopping when calibration is complete."""
    attempt = receipt.get('attempt')
    attempts = row['counted_attempts']
    if not _attempt_id(attempt) or attempt in attempts:
        return row
    concurrent = calibration_observation(receipt, policy, host)
    if concurrent is None:
        return row
    complete = min(row['complete_gates'] + 1, policy['pressure_calibration_gates'])
    overlap = min(row['concurrent_gates'] + concurrent, policy['pressure_concurrent_gates'])
    if (complete, overlap) == (row['complete_gates'], row['concurrent_gates']):
        return row
    return {**row, 'complete_gates': complete, 'concurrent_gates': overlap,
            'counted_attempts': [*attempts, attempt]}


def calibrated(row, policy):
    return (row['complete_gates'] >= policy['pressure_calibration_gates']
            and row['concurrent_gates'] >= policy['pressure_concurrent_gates'])


def pressure_breaches(sample, policy):
    """Return exceeded PSI limits, or None when the sample is incomplete."""
    if not complete_pressure(sample):
        return None
    breaches = {}
    for scope in ('host', 'workload'):
        for resource, kind in (('memory', 'some'), ('memory', 'full'), ('io', 'full')):
            observed = sample[scope][resource][kind]
            limit = policy[f'{resource}_{kind}_avg10_percent']
            if observed >= limit:
                reason = f'pressure_{scope}_{resource}_{kind}'
                breaches[reason] = {'code': reason, 'observed': observed, 'limit': limit, 'unit': 'percent'}
    return breaches


def pressure_decision(previous, calibration, sample, memory, policy, *, boot_id, now, max_gap):
    """Project a sample at its same-boot monotonic time in seconds. Missing memory is None."""
    # A reboot or interrupted sampling can invalidate a streak, but cannot clear an active hold.
    same_policy = previous.get('policy_version') == policy['policy_version']
    blocked = previous.get('blocked') if same_policy else None
    phase = 'enforcing' if calibrated(calibration, policy) else 'calibrating'
    if phase == 'calibrating' and blocked is None:
        return {}, {'phase': phase, 'available': complete_pressure(sample), 'refusal': None}
    same_boot = same_policy and previous.get('boot_id') == boot_id
    breaches = pressure_breaches(sample, policy)
    if same_boot and now <= previous['observed_at']:
        return previous, {'phase': phase, 'available': False, 'refusal': blocked}
    recent = same_boot and now - previous['observed_at'] <= max_gap
    pending = previous.get('pending', {}) if recent else {}
    healthy_since = previous.get('healthy_since') if recent else None
    state = {'policy_version': policy['policy_version'], 'boot_id': boot_id, 'observed_at': now,
             'pending': {}, 'healthy_since': None, 'blocked': blocked}

    if breaches:
        gap = policy['pressure_observation_gap_seconds']
        state['pending'] = {code: pending.get(code, now) for code in breaches}
        if blocked is None:
            state['blocked'] = next((detail for code, detail in breaches.items()
                                     if now - state['pending'][code] >= gap), None)
        elif blocked['code'] in breaches:
            state['blocked'] = breaches[blocked['code']]
    elif breaches == {} and blocked is not None and memory is not None:
        available, headroom = memory
        if (available >= policy['host_memory_resume_gib'] * GIB
                and (headroom is None or headroom >= policy['workload_memory_resume_gib'] * GIB)):
            since = now if healthy_since is None else healthy_since
            if now - since >= policy['healthy_resume_seconds']:
                state['blocked'] = None
            else:
                state['healthy_since'] = since
    return state, {'phase': phase, 'available': breaches is not None, 'refusal': state['blocked']}


def read_pressure_state(dir_fd, owner_uid):
    """Read the owner pressure state from the existing private reservation directory."""
    if dir_fd is None:
        return {}
    try:
        row = _read_private_json(
            PRESSURE_STATE, limit=4096, owner_uid=owner_uid, dir_fd=dir_fd,
            unsafe_error='Unsafe delivery pressure state',
        )
    except FileNotFoundError:
        return {}
    return _validate_pressure_state(row)


def _validate_pressure_state(state):
    fields = {'policy_version', 'boot_id', 'observed_at', 'pending', 'healthy_since', 'blocked'}
    if not isinstance(state, dict) or state.keys() != fields:
        raise ValueError('Invalid delivery pressure state')
    observed, boot = state.get('observed_at'), state.get('boot_id')
    pending, healthy, blocked = state.get('pending'), state.get('healthy_since'), state.get('blocked')

    def timestamp(value):
        return type(value) in (int, float) and 0 <= value <= 2**63

    if (type(state.get('policy_version')) is not int or not isinstance(boot, str) or not 0 < len(boot) <= 64
            or not timestamp(observed) or not isinstance(pending, dict)
            or any(not _PSI_CODE.fullmatch(key) or not timestamp(value) or value > observed
                   for key, value in pending.items())
            or (healthy is not None and (not timestamp(healthy) or healthy > observed))):
        raise ValueError('Invalid delivery pressure sample')
    if blocked is not None:
        if (not isinstance(blocked, dict) or blocked.keys() != {'code', 'observed', 'limit', 'unit'}
                or not isinstance(blocked.get('code'), str)
                or not _PSI_CODE.fullmatch(blocked['code']) or blocked.get('unit') != 'percent'
                or any(type(blocked.get(key)) not in (float, int) or not 0 <= blocked[key] <= 100
                       for key in ('observed', 'limit'))):
            raise ValueError('Invalid delivery pressure refusal')
    return state


def observe_pressure(dir_fd, owner_uid, *, calibration_path, host, boot_id, policy, write=None, previous=None,
                     memory_reader=None, pressure_reader=None, monotonic=None):
    """Sample under the reservation lock. Omit the writer for a read-only observation."""
    if not boot_id:
        raise ValueError('Missing boot identity for delivery pressure')
    if previous is None:
        previous = read_pressure_state(dir_fd, owner_uid)
    calibration_available = True
    try:
        calibration = read_calibration(calibration_path, owner_uid=owner_uid, host=host, policy=policy)
    except (OSError, ValueError, RecursionError):
        calibration_available = False
        calibration = {'complete_gates': 0, 'concurrent_gates': 0}
    try:
        memory = (read_memory if memory_reader is None else memory_reader)()
    except (OSError, ValueError, TypeError):
        memory = None
    now = (time.monotonic if monotonic is None else monotonic)()
    sample = (read_pressure if pressure_reader is None else pressure_reader)()
    state, result = pressure_decision(previous, calibration, sample, memory, policy,
                                      boot_id=boot_id, now=now, max_gap=PRESSURE_SAMPLE_MAX_GAP)
    write_error = None
    if write is not None and state and state != previous:
        try:
            write(dir_fd, PRESSURE_STATE, state)
        except OSError as exc:
            write_error = exc
    if result['refusal'] is None and write_error is not None:
        raise write_error
    braked = {'braked': sample['braked']} if isinstance(sample, dict) and 'braked' in sample else {}
    return {**result, **braked, 'calibration_available': calibration_available,
            'complete_gates': calibration['complete_gates'], 'concurrent_gates': calibration['concurrent_gates']}


def pressure_witness_stamp(path, *, owner_uid=0):
    """Identify the protected control witness without opening it for reading."""
    meta = path.stat(follow_symlinks=False)
    if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != owner_uid or meta.st_mode & 0o077
            or meta.st_nlink != 1):
        raise ValueError('Unsafe control epoch witness')
    return (meta.st_dev, meta.st_ino, meta.st_mtime_ns, meta.st_ctime_ns)


def watch_pressure_witness(store, epoch):
    """Bind a normal Watch epoch to its protected witness while control writers are excluded."""
    if type(epoch) is not int:
        return None
    with store.lock(_blocking=False):
        return _locked_pressure_witness(store, epoch)


def _locked_pressure_witness(store, epoch):
    control = store.state()
    if (control.get('mode') != 'normal' or control.get('epoch') != epoch
            or not control.get('setup') or store.foreign()):
        return None
    witness = store._read_witness(store.meta()['instance'])
    if witness is None or witness['epoch'] != epoch:
        return None
    return pressure_witness_stamp(store.witness_path, owner_uid=store.owner)


def _directory_identity(fd, owner):
    meta = os.fstat(fd)
    if not stat.S_ISDIR(meta.st_mode) or meta.st_uid != owner or stat.S_IMODE(meta.st_mode) != 0o700:
        raise ValueError('Unsafe pressure reservation directory')
    return [meta.st_dev, meta.st_ino]


def _pressure_digest(state):
    return hashlib.sha256(json.dumps(state, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def observe_watch_pressure(epoch, deadline_ns, witness_stamp):
    """Return a data-only proposal from the confined owner task."""
    import ce_admin_store as store
    import ce_core as core
    from ce_delivery_policy import read_policy
    from ce_peer import Refusal
    from ce_start_ready import StartReadyEnv, _start_ready_lock

    def active():
        store.admission_check()
        current_stamp = None
        try:
            control = store.read_json(core.VAR / 'admin/pub/status.json')
            current_stamp = pressure_witness_stamp(core.VAR / 'admin/control-epoch.json')
        except (OSError, ValueError, RecursionError):
            control = None
        if (not isinstance(control, dict) or control.get('mode') != 'normal' or control.get('ready') is not True
                or type(control.get('epoch')) is not int or control['epoch'] != epoch
                or current_stamp != witness_stamp):
            raise Refusal('watch_inactive', 'Watch control changed during pressure observation.')
        store.admission_check()

    env = StartReadyEnv()
    with store.admission_budget(deadline_ns):
        active()
        with _start_ready_lock(env) as fd:
            active()
            owner = env.expected_owner_uid()
            previous = read_pressure_state(fd, owner)
            proposal = {}

            def propose(directory_fd, _name, state):
                proposal.update(epoch=epoch, deadline_ns=deadline_ns, directory=_directory_identity(directory_fd, owner),
                                prior=_pressure_digest(previous), state=state)

            result = observe_pressure(fd, owner, calibration_path=env.resolved_calibration_path(),
                                      host=os.uname().nodename, boot_id=core.boot_id(), policy=read_policy(),
                                      write=propose, previous=previous)
            active()
            return {**result, 'proposal': proposal or None}


def _protected_stage_parent(fd, trusted_uid):
    """Find a staging parent owned by the trusted Store account on this filesystem."""
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    current = os.open('..', directory_flags, dir_fd=fd)
    try:
        destination_device = os.fstat(fd).st_dev
        while True:
            info = os.fstat(current)
            if info.st_dev != destination_device:
                raise ValueError('No protected staging directory on the pressure filesystem')
            if info.st_uid == trusted_uid and not info.st_mode & 0o022:
                result, current = current, None
                return result
            parent = os.open('..', directory_flags, dir_fd=current)
            parent_info = os.fstat(parent)
            if (parent_info.st_dev, parent_info.st_ino) == (info.st_dev, info.st_ino):
                os.close(parent)
                raise ValueError('No protected staging directory on the pressure filesystem')
            os.close(current)
            current = parent
    finally:
        if current is not None:
            os.close(current)


@contextlib.contextmanager
def _protected_pressure_stage(fd, trusted_uid):
    parent = _protected_stage_parent(fd, trusted_uid)
    try:
        stage = '.ce-delivery-pressure-' + secrets.token_hex(12)
        os.mkdir(stage, 0o700, dir_fd=parent)
        try:
            staging = os.open(stage, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
            try:
                _directory_identity(staging, trusted_uid)
                yield staging
            finally:
                os.close(staging)
        finally:
            os.rmdir(stage, dir_fd=parent)
    finally:
        os.close(parent)


def _replace_pressure_state(fd, state, owner, group, deadline_ns, trusted_uid):
    """Commit the fixed owner record while the caller holds both decision locks."""
    with _protected_pressure_stage(fd, trusted_uid) as staging:
        name = 'record'
        tmp = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                      0o600, dir_fd=staging)
        try:
            with os.fdopen(tmp, 'wb') as stream:
                os.fchown(stream.fileno(), owner, group)
                os.fchmod(stream.fileno(), 0o600)
                stream.write(json.dumps(state, separators=(',', ':')).encode() + b'\n')
                stream.flush()
                os.fsync(stream.fileno())
            if time.monotonic_ns() >= deadline_ns:
                from ce_peer import Refusal
                raise Refusal('admission_deadline', 'Watch pressure commit expired.')
            os.replace(name, PRESSURE_STATE, src_dir_fd=staging, dst_dir_fd=fd)
            os.fsync(fd)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(name, dir_fd=staging)


def commit_watch_pressure(store, state_dir, proposal, *, epoch, started_ns, deadline_ns, witness, owner, group, policy, boot):
    """Compare and replace the owner state inside the same protected lock used by Stop."""
    from ce_peer import Refusal
    from ce_start_ready import _open_state_dir

    fields = {'epoch', 'deadline_ns', 'directory', 'prior', 'state'}
    if (not isinstance(proposal, dict) or proposal.keys() != fields
            or type(proposal['epoch']) is not int or proposal['epoch'] != epoch
            or type(proposal['deadline_ns']) is not int or proposal['deadline_ns'] != deadline_ns
            or not isinstance(proposal['directory'], list) or len(proposal['directory']) != 2
            or any(type(item) is not int or not 0 <= item < 2**64 for item in proposal['directory'])
            or not isinstance(proposal['prior'], str) or not re.fullmatch(r'[0-9a-f]{64}', proposal['prior'])):
        raise ValueError('Invalid Watch pressure proposal')
    state = _validate_pressure_state(proposal['state'])
    observed_ns = round(state['observed_at'] * 1_000_000_000)
    if (state['policy_version'] != policy['policy_version'] or state['boot_id'] != boot
            or not started_ns <= observed_ns <= time.monotonic_ns() or observed_ns >= deadline_ns):
        raise ValueError('Invalid Watch pressure proposal observation')

    fd = _open_state_dir(state_dir, owner_uid=owner, create=False)
    if fd is None:
        raise Refusal('pressure_state_changed', 'The pressure reservation directory disappeared.')
    try:
        return _commit_pressure_locked(store, state_dir, fd, proposal, epoch, deadline_ns, witness, owner, group)
    except BlockingIOError:
        raise Refusal('pressure_commit_deferred', 'Watch pressure will be sampled again on the next sweep.') from None
    finally:
        os.close(fd)


def _commit_pressure_locked(store, state_dir, fd, proposal, epoch, deadline_ns, witness, owner, group):
    from ce_peer import Refusal
    from ce_start_ready import _open_state_dir

    lock = os.open('start-ready.lock', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd)
    try:
        info = os.fstat(lock)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_mode & 0o077 or info.st_nlink != 1:
            raise ValueError('Unsafe pressure reservation lock')
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with store.lock(_blocking=False):
            if _locked_pressure_witness(store, epoch) != witness:
                raise Refusal('watch_inactive', 'Watch control changed during pressure observation.')
            current_fd = _open_state_dir(state_dir, owner_uid=owner, create=False)
            if current_fd is None:
                raise Refusal('pressure_state_changed', 'The pressure reservation directory disappeared.')
            try:
                current = _directory_identity(current_fd, owner)
                named_lock = os.stat('start-ready.lock', dir_fd=current_fd, follow_symlinks=False)
            finally:
                os.close(current_fd)
            previous = read_pressure_state(fd, owner)
            if (current != proposal['directory'] or _directory_identity(fd, owner) != current
                    or (named_lock.st_dev, named_lock.st_ino) != (info.st_dev, info.st_ino)
                    or _pressure_digest(previous) != proposal['prior']):
                raise Refusal('pressure_state_changed', 'The pressure proposal no longer matches the reservation state.')
            state = proposal['state']
            if (previous.get('boot_id') == state['boot_id'] and previous.get('policy_version') == state['policy_version']
                    and state['observed_at'] <= previous['observed_at']):
                raise Refusal('pressure_state_changed', 'The pressure observation is older than the current state.')
            _replace_pressure_state(fd, state, owner, group, deadline_ns, store.owner)
    finally:
        os.close(lock)


def journal_rows(dir_fd, owner_uid):
    if dir_fd is None:
        return []
    try:
        rows = _read_private_json(
            JOURNAL, limit=JOURNAL_BYTES, owner_uid=owner_uid, dir_fd=dir_fd,
            unsafe_error='Unsafe refusal journal', size_error='Refusal journal exceeds its size limit',
        )
    except FileNotFoundError:
        return []
    if not isinstance(rows, list) or len(rows) > JOURNAL_LIMIT or any(not isinstance(row, dict) for row in rows):
        raise ValueError('Invalid refusal journal')
    return rows


def update_journal(rows, *, source, candidate, now, policy, refusal, eligible=None, admitted=False):
    """Coalesce observations of an active block. A different verdict ends that period."""
    if eligible is not None:
        for row in rows:
            if (row.get('source') == source and row.get('active') is True and row.get('candidate') not in eligible
                    and (refusal is None or row.get('candidate') != candidate)):
                row['active'] = False
    current = next((row for row in reversed(rows) if row.get('active') is True
                    and row.get('source') == source and row.get('candidate') == candidate), None)
    version = policy['policy_version']
    if current is not None:
        if (refusal is not None and current.get('reason') == refusal.code and current.get('policy_version') == version
                and now >= current['last_at']):
            rows.remove(current)
            current['observations'] += 1
        elif refusal is not None or admitted:
            current['active'] = False
            current = None
    if refusal is not None:
        if current is None:
            current = {'first_at': now, 'source': source, 'candidate': candidate, 'reason': refusal.code,
                       'category': _category(refusal.code),
                       'policy_version': version, 'observations': 1, 'active': True}
        observed, limit, unit = refusal.detail.get('observed'), refusal.detail.get('limit'), refusal.detail.get('unit')
        current.update(last_at=now, blocked_seconds=round(now - current['first_at'], 3),
                       observed=observed, limit=limit, unit=unit)
        rows.append(current)
    return rows[-JOURNAL_LIMIT:]


def _category(code):
    if code in ('host_memory_low', 'workload_memory_low'):
        return 'memory'
    if code.endswith(('_unreadable', '_unavailable', '_unknown', '_unproved')):
        return 'missing_evidence'
    if code.startswith('pressure_'):
        return 'pressure'
    if code == 'pod_build_slots_low':
        return 'pod_slots'
    return 'eligibility'


def china_iso_week(ts):
    """Return the China-time (UTC+8) ISO week key `YYYY-Www` for POSIX timestamp `ts`."""
    when = dt.datetime.fromtimestamp(float(ts), CHINA_TZ).date()
    iso_year, iso_week, _ = when.isocalendar()
    return f'{iso_year:04d}-W{iso_week:02d}'


def china_week_bounds(week_key):
    """Return `(start_ts, end_ts)` in POSIX seconds for China-time ISO week `YYYY-Www`."""
    if not isinstance(week_key, str) or not WEEK_KEY_RE.fullmatch(week_key):
        raise ValueError(f'Invalid ISO week key: {week_key!r}')
    year = int(week_key[:4])
    week = int(week_key[6:])
    monday = dt.date.fromisocalendar(year, week, 1)
    start = dt.datetime(monday.year, monday.month, monday.day, tzinfo=CHINA_TZ)
    end = start + dt.timedelta(days=7)
    return start.timestamp(), end.timestamp()


def _recent_china_weeks(now, num_weeks=2):
    when = dt.datetime.fromtimestamp(float(now), CHINA_TZ).date()
    monday = when - dt.timedelta(days=when.weekday())
    return [china_iso_week(dt.datetime(
        (monday - dt.timedelta(days=7 * offset)).year,
        (monday - dt.timedelta(days=7 * offset)).month,
        (monday - dt.timedelta(days=7 * offset)).day,
        12, 0, tzinfo=CHINA_TZ,
    ).timestamp()) for offset in range(max(1, int(num_weeks)))]


def _empty_week_bucket(now, *, count_pass=True):
    ts = float(now)
    return {
        'first_at': ts,
        'last_at': ts,
        'first_pass_at': ts if count_pass else None,
        'last_pass_at': ts if count_pass else None,
        'passes': 0,
        'gaps': 0,
        'never_started': {'total': 0, 'by_reason': {}},
        'empty_episodes': {'count': 0, 'seconds': 0.0, 'by_reason': {}},
        'idle_episodes': 0,
        'unready_episodes': 0,
    }


def default_weekly_counters():
    return {'schema': WEEKLY_SCHEMA, 'measured_since': None, 'weeks': {}}


def _finite_nonneg(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _nonneg_int(value):
    return type(value) is int and value >= 0


def _sanitize_reason(reason):
    if not isinstance(reason, str):
        return 'unknown'
    clean = re.sub(r'[^A-Za-z0-9._:-]+', '_', reason.strip())[:64]
    return clean or 'unknown'


def validate_weekly_counters(doc):
    """Validate and normalize a bounded durable weekly-counters document, or return None on corruption."""
    if not isinstance(doc, dict) or doc.get('schema') != WEEKLY_SCHEMA:
        return None
    measured_since = doc.get('measured_since')
    if measured_since is not None and not _finite_nonneg(measured_since):
        return None
    raw_weeks = doc.get('weeks')
    if not isinstance(raw_weeks, dict) or len(raw_weeks) > WEEKLY_MAX_WEEKS * 2:
        return None
    weeks = {}
    for key, bucket in raw_weeks.items():
        if not isinstance(key, str) or not WEEK_KEY_RE.fullmatch(key) or not isinstance(bucket, dict):
            return None
        first_at, last_at = bucket.get('first_at'), bucket.get('last_at')
        if not _finite_nonneg(first_at) or not _finite_nonneg(last_at) or last_at < first_at:
            return None
        passes, gaps = bucket.get('passes', 0), bucket.get('gaps', 0)
        idle_ep, unready_ep = bucket.get('idle_episodes', 0), bucket.get('unready_episodes', 0)
        if not all(_nonneg_int(v) for v in (passes, gaps, idle_ep, unready_ep)):
            return None
        legacy_raw = bucket.get('legacy_unverified', False)
        if type(legacy_raw) is not bool:
            return None
        has_pass_ts = 'first_pass_at' in bucket or 'last_pass_at' in bucket
        if has_pass_ts:
            legacy_unverified = legacy_raw
            fp_raw, lp_raw = bucket.get('first_pass_at'), bucket.get('last_pass_at')
            if passes == 0:
                if fp_raw is not None or lp_raw is not None:
                    return None
                first_pass_at, last_pass_at = None, None
            elif legacy_unverified and fp_raw is None and lp_raw is None:
                first_pass_at, last_pass_at = None, None
            else:
                if not _finite_nonneg(fp_raw) or not _finite_nonneg(lp_raw) or lp_raw < fp_raw:
                    return None
                first_pass_at, last_pass_at = float(fp_raw), float(lp_raw)
        else:
            # Legacy buckets without separate pass timestamps retain totals but cannot prove complete coverage.
            legacy_unverified = True
            first_pass_at = None
            last_pass_at = None
        ns = bucket.get('never_started') or {'total': 0, 'by_reason': {}}
        ee = bucket.get('empty_episodes') or {'count': 0, 'seconds': 0.0, 'by_reason': {}}
        if (not isinstance(ns, dict) or not _nonneg_int(ns.get('total', 0))
                or not isinstance(ns.get('by_reason', {}), dict)
                or len(ns.get('by_reason', {})) > WEEKLY_REASON_LIMIT):
            return None
        ns_reasons = {}
        for rk, rv in ns.get('by_reason', {}).items():
            if not isinstance(rk, str) or not rk or len(rk) > 64 or not _nonneg_int(rv):
                return None
            ns_reasons[rk] = rv
        if (not isinstance(ee, dict) or not _nonneg_int(ee.get('count', 0))
                or not _finite_nonneg(ee.get('seconds', 0.0))
                or not isinstance(ee.get('by_reason', {}), dict)
                or len(ee.get('by_reason', {})) > WEEKLY_REASON_LIMIT):
            return None
        ee_reasons = {}
        for rk, rv in ee.get('by_reason', {}).items():
            if not isinstance(rk, str) or not rk or len(rk) > 64 or not _finite_nonneg(rv):
                return None
            ee_reasons[rk] = round(float(rv), 3)
        weeks[key] = {
            'first_at': float(first_at),
            'last_at': float(last_at),
            'first_pass_at': first_pass_at,
            'last_pass_at': last_pass_at,
            'passes': passes,
            'gaps': gaps,
            'never_started': {'total': ns.get('total', 0), 'by_reason': ns_reasons},
            'empty_episodes': {'count': ee.get('count', 0), 'seconds': round(float(ee.get('seconds', 0.0)), 3),
                               'by_reason': ee_reasons},
            'idle_episodes': idle_ep,
            'unready_episodes': unready_ep,
            **({'legacy_unverified': True} if legacy_unverified else {}),
        }
    kept_keys = sorted(weeks)[-WEEKLY_MAX_WEEKS:]
    return {
        'schema': WEEKLY_SCHEMA,
        'measured_since': float(measured_since) if measured_since is not None else None,
        'weeks': {k: weeks[k] for k in kept_keys},
    }


def read_weekly_counters(dir_fd, owner_uid):
    """Read `delivery-weekly-counters.json` from an opened private state directory."""
    if dir_fd is None:
        return default_weekly_counters()
    try:
        raw_doc = _read_private_json(
            WEEKLY_COUNTERS, limit=WEEKLY_COUNTERS_BYTES, owner_uid=owner_uid, dir_fd=dir_fd,
            unsafe_error='Unsafe weekly counters file', size_error='Weekly counters exceed size limit',
        )
    except FileNotFoundError:
        return default_weekly_counters()
    parsed = validate_weekly_counters(raw_doc)
    if parsed is None:
        raise ValueError('Invalid weekly counters')
    return parsed


def read_weekly_counters_file(path, *, owner_uid=None):
    """Read `delivery-weekly-counters.json` safely by path, returning None if absent or unreadable."""
    try:
        raw_doc = _read_private_json(
            pathlib.Path(path), limit=WEEKLY_COUNTERS_BYTES, owner_uid=owner_uid, mode_mask=0o022,
            unsafe_error='Unsafe weekly counters file',
        )
    except (OSError, ValueError, RecursionError):
        return None
    return validate_weekly_counters(raw_doc) if raw_doc is not None else None


def record_weekly_pass(doc, *, now, never_started_reason=None, empty_episode_seconds=None,
                       empty_reason='proved_empty', idle_new=0, unready_new=0, gap=False,
                       count_pass=True):
    """Record one Watch/start-ready observation into bounded durable China-ISO-week buckets."""
    ts = float(now)
    state = validate_weekly_counters(doc) or default_weekly_counters()
    if state['measured_since'] is None or ts < state['measured_since']:
        state['measured_since'] = ts
    week_key = china_iso_week(ts)
    bucket = state['weeks'].get(week_key)
    prev_passes = bucket['passes'] if bucket is not None else 0
    prev_last_pass = bucket['last_pass_at'] if bucket is not None else None
    if bucket is None:
        bucket = _empty_week_bucket(ts, count_pass=count_pass)
        state['weeks'][week_key] = bucket
    bucket['first_at'] = min(bucket['first_at'], ts)
    bucket['last_at'] = max(bucket['last_at'], ts)
    observed_gap = bool(
        count_pass and prev_passes > 0 and prev_last_pass is not None
        and ts - prev_last_pass > WEEKLY_COVERAGE_GAP_SECONDS
    )
    if count_pass:
        bucket['passes'] += 1
        bucket['first_pass_at'] = ts if bucket['first_pass_at'] is None else min(bucket['first_pass_at'], ts)
        bucket['last_pass_at'] = ts if bucket['last_pass_at'] is None else max(bucket['last_pass_at'], ts)
    if gap or observed_gap:
        bucket['gaps'] += 1
    if never_started_reason is not None:
        ns = bucket['never_started']
        ns['total'] += 1
        _bump_bounded_reason(ns['by_reason'], _sanitize_reason(never_started_reason), 1)
    if empty_episode_seconds is not None and _finite_nonneg(empty_episode_seconds):
        dur = round(float(empty_episode_seconds), 3)
        ee = bucket['empty_episodes']
        ee['count'] += 1
        ee['seconds'] = round(ee['seconds'] + dur, 3)
        _bump_bounded_reason(ee['by_reason'], _sanitize_reason(empty_reason), dur, round_digits=3)
    if type(idle_new) is int and idle_new > 0:
        bucket['idle_episodes'] += idle_new
    if type(unready_new) is int and unready_new > 0:
        bucket['unready_episodes'] += unready_new
    kept_keys = sorted(state['weeks'])[-WEEKLY_MAX_WEEKS:]
    state['weeks'] = {k: state['weeks'][k] for k in kept_keys}
    return state


def record_empty_episode_journal(rows, *, opened_at, closed_at, policy, reason='proved_empty'):
    """Append a bounded closed empty-episode duration entry to `#1058`'s refusal journal."""
    dur = round(max(0.0, float(closed_at) - float(opened_at)), 3)
    entry = {
        'first_at': float(opened_at),
        'last_at': float(closed_at),
        'source': 'watch_empty',
        'candidate': None,
        'reason': _sanitize_reason(reason),
        'category': 'empty_queue',
        'policy_version': policy['policy_version'],
        'observations': 1,
        'active': False,
        'blocked_seconds': dur,
        'duration_seconds': dur,
        'observed': None,
        'limit': None,
        'unit': 'seconds',
    }
    updated = list(rows)
    updated.append(entry)
    return updated[-JOURNAL_LIMIT:]


def _format_duration_short(seconds):
    total = int(round(max(0.0, float(seconds))))
    if total < 60:
        return f'{total}s'
    mins = total // 60
    if mins < 60:
        return f'{mins}m'
    hours, rem = divmod(mins, 60)
    return f'{hours}h {rem}m' if rem else f'{hours}h'


def _stale_episode_counts_by_week(stale_waits):
    """Fallback per-week dated episode counts from Watch's bounded stale_waits history."""
    idle_by_week, unready_by_week = {}, {}
    if not isinstance(stale_waits, dict):
        return idle_by_week, unready_by_week
    for item in stale_waits.get('idle_episodes') or ():
        if isinstance(item, dict) and _finite_nonneg(item.get('since')):
            wk = china_iso_week(item['since'])
            idle_by_week[wk] = idle_by_week.get(wk, 0) + 1
    for item in stale_waits.get('unready_episodes') or ():
        if isinstance(item, dict) and _finite_nonneg(item.get('since')):
            wk = china_iso_week(item['since'])
            unready_by_week[wk] = unready_by_week.get(wk, 0) + 1
    return idle_by_week, unready_by_week


def build_weekly_view(*, start_ready_counters=None, watch_counters=None, stale_waits=None,
                      now=None, num_weeks=2):
    """Build the unified weekly delivery counter view for Workboard and 09:00 digest.

    Gaps and partial weeks always state `not measured`. Missing or unreadable durable stores never read as zero.
    """
    ts = time.time() if now is None else float(now)
    sr_doc = validate_weekly_counters(start_ready_counters) if start_ready_counters is not None else None
    w_doc = validate_weekly_counters(watch_counters) if watch_counters is not None else None
    idle_fb, unready_fb = _stale_episode_counts_by_week(stale_waits)

    week_keys = _recent_china_weeks(ts, num_weeks=num_weeks)
    current_week = week_keys[0]

    def _source_covers_week(doc, bucket, start_ts, end_ts):
        if doc is None or bucket is None or bucket['passes'] <= 0 or bucket['gaps'] > 0:
            return False
        if bucket.get('legacy_unverified'):
            return False
        measured = doc.get('measured_since')
        if measured is None or measured > start_ts + WEEKLY_COVERAGE_GAP_SECONDS:
            return False
        first_pass = bucket.get('first_pass_at')
        last_pass = bucket.get('last_pass_at')
        if first_pass is None or last_pass is None:
            return False
        if first_pass > start_ts + WEEKLY_COVERAGE_GAP_SECONDS:
            return False
        if last_pass < end_ts - WEEKLY_COVERAGE_GAP_SECONDS:
            return False
        return True

    rows = []
    for wk in week_keys:
        start_ts, end_ts = china_week_bounds(wk)
        sr_b = sr_doc['weeks'].get(wk) if sr_doc else None
        w_b = w_doc['weeks'].get(wk) if w_doc else None
        if sr_b is None and w_b is None and wk not in idle_fb and wk not in unready_fb:
            rows.append({
                'week': wk,
                'coverage': 'not_measured',
                'never_started': None,
                'never_started_by_reason': {},
                'empty_episodes': None,
                'empty_seconds': None,
                'idle_episodes': None,
                'unready_episodes': None,
                'summary': f'{wk}: not measured',
            })
            continue

        ns_reasons = {}
        ns_obs = 0
        for b in (sr_b, w_b):
            if not b:
                continue
            ns_obs += b['never_started']['total']
            for rk, rv in b['never_started']['by_reason'].items():
                ns_reasons[rk] = ns_reasons.get(rk, 0) + rv
        ns_total = ns_obs if (sr_b is not None or ns_obs > 0) else None

        ee_count_obs = 0
        ee_sec_obs = 0.0
        for b in (sr_b, w_b):
            if not b:
                continue
            ee_count_obs += b['empty_episodes']['count']
            ee_sec_obs = round(ee_sec_obs + b['empty_episodes']['seconds'], 3)
        has_ee = w_b is not None or ee_count_obs > 0 or ee_sec_obs > 0.0
        ee_count = ee_count_obs if has_ee else None
        ee_seconds = ee_sec_obs if has_ee else None

        if w_b is not None:
            idle_count = w_b['idle_episodes'] + (sr_b['idle_episodes'] if sr_b is not None else 0)
            unready_count = w_b['unready_episodes'] + (sr_b['unready_episodes'] if sr_b is not None else 0)
        else:
            if wk in idle_fb:
                idle_count = idle_fb[wk]
            elif sr_b is not None and sr_b['idle_episodes'] > 0:
                idle_count = sr_b['idle_episodes']
            else:
                idle_count = None
            if wk in unready_fb:
                unready_count = unready_fb[wk]
            elif sr_b is not None and sr_b['unready_episodes'] > 0:
                unready_count = sr_b['unready_episodes']
            else:
                unready_count = None

        total_gaps = (sr_b['gaps'] if sr_b else 0) + (w_b['gaps'] if w_b else 0)
        both_complete = (
            ts >= end_ts
            and _source_covers_week(sr_doc, sr_b, start_ts, end_ts)
            and _source_covers_week(w_doc, w_b, start_ts, end_ts)
        )
        if total_gaps > 0:
            coverage = 'gap'
        elif not both_complete:
            coverage = 'partial'
        else:
            coverage = 'complete'

        reason_parts = ', '.join(f'{k} {v}' for k, v in sorted(ns_reasons.items(), key=lambda p: (-p[1], p[0]))[:4])
        ns_label = (
            'never-started unknown'
            if ns_total is None
            else f'never-started {ns_total}' + (f' ({reason_parts})' if reason_parts else '')
        )
        ee_label = (
            'empty unknown'
            if ee_count is None
            else f'empty {ee_count}' + (f' ({_format_duration_short(ee_seconds)})' if ee_count or (ee_seconds or 0.0) > 0 else '')
        )
        idle_label = 'idle unknown' if idle_count is None else f'idle {idle_count}'
        unready_label = 'unready unknown' if unready_count is None else f'unready {unready_count}'
        parts = [ns_label, ee_label, idle_label, unready_label]
        if coverage == 'gap':
            parts.append(f'gaps ({total_gaps}): not measured')
        elif coverage == 'partial':
            parts.append('partial week: not measured')
        rows.append({
            'week': wk,
            'coverage': coverage,
            'never_started': ns_total,
            'never_started_by_reason': ns_reasons,
            'empty_episodes': ee_count,
            'empty_seconds': ee_seconds,
            'idle_episodes': idle_count,
            'unready_episodes': unready_count,
            'summary': f"{wk}: {' · '.join(parts)}",
        })

    return {
        'schema': 'ce-weekly-delivery/v1',
        'current_week': current_week,
        'weeks': rows,
    }


def weekly_view_from_reader(read, now, *, num_weeks=2):
    """Build the unified weekly delivery view from a named projection reader without raising on unavailable inputs."""
    def _safe(name):
        try:
            return read(name)
        except Exception:
            return None

    return build_weekly_view(
        start_ready_counters=_safe('delivery_weekly_counters'),
        watch_counters=_safe('watch_weekly_counters'),
        stale_waits=_safe('stale_waits'),
        now=now,
        num_weeks=num_weeks,
    )
