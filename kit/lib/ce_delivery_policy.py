"""Read the delivery capacity policy from the same kit as its consumer."""
import json
import pathlib

POLICY = pathlib.Path(__file__).resolve().parents[1] / 'templates/delivery-policy.json'

# Current governed envelopes. Raising capacity beyond these limits requires code review as well
# as a policy edit. The whole-suite lock stays mandatory regardless of policy data.
LIMITS = {
    'schema_version': (1, 1),
    'policy_version': (1, 2**31 - 1),
    'min_free_build_slots': (2, 16),
    'pod_total_cap': (1, 24),
    'pod_build_cap': (1, 16),
    'pod_review_cap': (1, 8),
    'host_memory_floor_gib': (12, 1024),
    'host_memory_resume_gib': (16, 1024),
    'workload_memory_floor_gib': (8, 1024),
    'workload_memory_resume_gib': (10, 1024),
    'pressure_calibration_gates': (10, 100),
    'pressure_concurrent_gates': (3, 100),
    'pressure_observation_gap_seconds': (10, 300),
    'healthy_resume_seconds': (60, 600),
    'train_batch_cap': (1, 8),
    'whole_suite_gate_count': (1, 1),
    'train_gate_jobs': (1, 12),
    'train_chromium_jobs': (1, 5),
    'coordinator_focus_jobs': (1, 4),
    'coordinator_focus_locked_jobs': (1, 2),
    'test_split_seconds': (1, 3600),
    'auto_jobs_multiplier': (1, 2),
    'auto_jobs_cpu_cutoff': (1, 4),
}
PRESSURE_LIMITS = {'memory_some_avg10_percent': 1, 'memory_full_avg10_percent': 0.1,
                   'io_full_avg10_percent': 2}
RETIRED = frozenset({'hosted_nightly_cron', 'hosted_weekly_cron', 'hosted_shard_seconds', 'hosted_max_shards',
                     'train_focus_jobs', 'train_focus_jobs_free', 'pin_jobs', 'coordinator_initial_cap',
                     'coordinator_staged_cap', 'coordinator_step', 'stage_healthy_gates', 'slowdown_window_gates',
                     'slowdown_percent_of_baseline'})


def _unique(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError('duplicate delivery policy key')
    return values


def read_policy(path=None):
    """Refuse incomplete or malformed policy without supplying fallback limits."""
    with (POLICY if path is None else pathlib.Path(path)).open('rb') as stream:
        raw = stream.read(8193)
    if len(raw) > 8192:
        raise ValueError('Delivery policy exceeds 8 KiB')
    data = json.loads(raw, object_pairs_hook=_unique)
    required = LIMITS.keys() | PRESSURE_LIMITS.keys()
    if not isinstance(data, dict) or not (required <= data.keys() <= (required | RETIRED)):
        raise ValueError('Delivery policy fields do not match the schema')
    for key in RETIRED:
        data.pop(key, None)
    for key, (minimum, maximum) in LIMITS.items():
        if type(data[key]) is not int or not minimum <= data[key] <= maximum:
            raise ValueError(f'Delivery policy {key} must be an integer in [{minimum}, {maximum}]')
    for key, maximum in PRESSURE_LIMITS.items():
        if type(data[key]) not in (int, float) or not 0 < data[key] <= maximum:
            raise ValueError(f'Delivery policy {key} must be a percentage in (0, {maximum}]')
    if not (
        data['pod_build_cap'] + data['pod_review_cap'] == data['pod_total_cap']
        and data['min_free_build_slots'] <= data['pod_build_cap']
        and data['host_memory_resume_gib'] > data['host_memory_floor_gib']
        and data['workload_memory_resume_gib'] > data['workload_memory_floor_gib']
        and data['pressure_concurrent_gates'] <= data['pressure_calibration_gates']
        and data['pressure_observation_gap_seconds'] <= data['healthy_resume_seconds']
        and data['memory_full_avg10_percent'] <= data['memory_some_avg10_percent']
        and data['train_chromium_jobs'] <= data['train_gate_jobs']
        and data['coordinator_focus_locked_jobs'] <= data['coordinator_focus_jobs']
    ):
        raise ValueError('Delivery policy limits disagree')
    return data


def pod_capacity_drift(policy, config):
    """Report only drift in the three governed caps, preserving the owner's other settings."""
    if not isinstance(config, dict) or config.get('status') != 'ok':
        return 'Effective Pod configuration unavailable'
    roles = config.get('max_active_workers_by_role')
    roles = roles if isinstance(roles, dict) else {}
    caps = (('total', config.get('max_active_workers'), policy['pod_total_cap']),
            ('build', roles.get('implement'), policy['pod_build_cap']),
            ('review', roles.get('review'), policy['pod_review_cap']))
    return ', '.join(f'{name} cap is {actual if type(actual) is int else "unavailable"} (reviewed {expected})'
                     for name, actual, expected in caps if type(actual) is not int or actual != expected)
