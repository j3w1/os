"""Native, request-bound callers of CE's existing typed operations (PES #163 R14).

The public endpoint accepts no principal, source, role label, command transport or
verified-binding claim. Root derives a binding from Flow and protected records.
The binding follows an operation through the ordinary planner, locks, executor
and receipts. Native reads never run while Store.lock is held.
"""
from __future__ import annotations

import copy
import functools
import hashlib
import json
import logging
import os
import re
import subprocess
import time

import om_admin_capabilities as caps
import om_admin_store as st
import om_core as c
import om_decisions as decisions
import om_telegram_results as work
from om_owner_requests import Refused

SCHEMA = 'ce-operation-caller/v1'
GITHUB_LABEL_DELETE = 'github.labels.delete'
GITHUB_LABEL_DELETE_DUTY = 'github-label-delete'
# These are actual registry rows, not prefixes or a second operation registry.
HOST = frozenset({
    'ce.update_status', 'ce.projects', 'ce.previews', 'ce.evidence', 'ce.orca', 'ce.host_check', 'ce.net',
    'dev.journal', 'dev.release.plan', 'dev.release.install', 'dev.release.auto_install_on', 'dev.system.maintain', 'dev.config.replace',
    'dev.hermes.restart', 'dev.hermes.configure', 'dev.unit.start', 'dev.preview.down',
    'dev.host.check', 'dev.orca.status', 'dev.orca.maintain', 'dev.reboot',
    'edge.health', 'edge.preview.list', 'edge.preview.remove',
    'owner.exec',
    'owner.file.send',
    'dev.roles.start', 'dev.roles.park', 'dev.roles.resume', 'dev.roles.retire',
    'dev.roles.reconcile', 'dev.roles.reestablish', 'dev.roles.park_idle', 'dev.roles.switch',
})
REPOSITORY = frozenset({
    'ce.tasks', 'git.push', 'github.main', 'github.read', 'github.issue.comment', 'github.issue.create', 'github.issue.edit',
    'github.pr.create', 'github.pr.merge', 'github.actions.rerun_failed', 'github.attribution', GITHUB_LABEL_DELETE,
})
# These have no repository selector. The exact routed request supplies scope;
# their existing protected input, Default and secrets policies remain in charge.
REQUEST_SCOPED = frozenset({
    'github.identity', 'admin.ops', 'admin.capabilities', 'work.overview', 'work.decisions',
    'dev.roles.status', 'secrets.reveal', 'secrets.tree', 'secrets.plan', 'secrets.input',
    'secrets.delete', 'secrets.recovery', 'secrets.restore', 'secrets.pm.tree', 'secrets.pm.search',
    'secrets.pm.show', 'secrets.pm.value', 'secrets.pm.password', 'secrets.pm.entry.add',
    'secrets.pm.entry.remove', 'secrets.pm.restore', 'secrets.pm.account.move', 'secrets.pm.note',
    'secrets.pm.default.propose', 'secrets.pm.proposal', 'secrets.pm.sync', 'secrets.pm.import',
    'secrets.pm.audit', 'secrets.pm.removed', 'secrets.pm.cert.list', 'secrets.pm.cert.revoke',
    'secrets.pm.account.add', 'secrets.pm.account.edit', 'secrets.pm.account.remove',
    'secrets.pm.field.remove',
})
DIRECTOR_SWEEP = frozenset({'ce.update_status', 'ce.projects', 'ce.previews', 'ce.orca',
    'dev.orca.status', 'dev.host.check', 'edge.health', 'edge.preview.list'})
ONE_OFF_READ = frozenset({'admin.capabilities', 'work.overview', 'work.decisions'})
# #386 D2: the caller roles recipient_binding can build. Any other role is refused before every branch.
ROLE_CALLERS = work.ROLE_TARGETS
CALLER_ROLES = frozenset(ROLE_CALLERS + ('one-off',))
# The Director (role record `director`, caller role `director`) is deny-by-default. Its read duty
# keeps its two exact shapes. Beyond that it calls only CLAUDE_DIRECTOR_ROWS: under its own routed owner request,
# under `director-status-sweep`, or under DIRECTOR_DUTY for a host row that is not on j3w1's confirmation list.
DIRECTOR_READ_DUTY = 'director-record-read'
DIRECTORS = frozenset({'director'})
# The host row the Director never calls as a typed caller: `owner.exec` (it has its own shell; a typed row
# would only add a detached route to root).
CLAUDE_DIRECTOR_HOST = HOST - {'owner.exec'}
# Its record rows are the request-scoped ones without the secrets rows (it has the secrets CLI).
CLAUDE_DIRECTOR_ROWS = CLAUDE_DIRECTOR_HOST | {row for row in REQUEST_SCOPED if not row.startswith('secrets.')}
# j3w1's standing delegation to the Claude Director: every CLAUDE_DIRECTOR_HOST row that
# om_decisions.confirm_row does not list. A listed row needs j3w1's own decision each time.
DIRECTOR_DUTY = 'director-standing-delegation'
PUBLIC = HOST | REPOSITORY | REQUEST_SCOPED


SENDER_FACTS = ('incarnationId', 'executionHostId', 'agentIdentity')


def _bound(sender, expected):
    return all(isinstance(expected.get(key), str) and expected[key] and sender.get(key) == expected[key]
               for key in SENDER_FACTS)


class CallerFlow:
    """Thin role-binding context for typed operation callers."""

    def __init__(self, admin, *, roles=None, native=None):
        self.admin = admin
        self.roles = roles
        self.native = native

    def role(self, role, project=None):
        from om_roles_thin import RoleRecords
        records = self.roles or RoleRecords(self.admin.store)
        row = records.get(role, project)
        if not row or row.get('state') != 'running':
            raise Refused('No running role record.')
        return work.target_ref(row)

    def role_reader(self, record):
        return work.target_ref(record)

    def reconcile_requests(self, *_args, **_kwargs):
        return None


def _coordinator_process(sender, peer):
    """Join the observed pane to the guarded launch and require that the connector descends from it."""
    from om_agents import normalize
    from om_coordinator_launch import Refused as LaunchRefused, _valid_coordinator_record, coordinator_status_path
    from om_roles_thin import process_stat, read_status_file

    try:
        receipt = read_status_file(coordinator_status_path(sender['worktreePath'], sender['handle']))
        if (not _valid_coordinator_record(receipt) or receipt['boot_id'] != c.boot_id()
                or receipt['route']['agent'] != normalize(sender['agentIdentity'])
                or any(receipt['terminal'][field] != sender[field] for field in
                       ('handle', 'incarnationId', 'tabId', 'leafId', 'worktreePath'))):
            raise ValueError('Coordinator launch receipt differs from the live pane.')
        process = receipt['process']
        if peer is not None:
            _check_coordinator_peer(process, peer)
        else:
            observed = process_stat(process['pid'])
            if observed['uid'] != c.uidgid()[0] or observed['start_ticks'] != process['start_ticks']:
                raise ValueError('Coordinator launch process changed.')
    except (OSError, ValueError, LaunchRefused, RecursionError):
        raise Refused('The verified coordinator launch does not match this caller.') from None


def _role_sender(flow, req, peer, *, follow_proofs=None):
    """Verify kernel-pinned Orca caller against active fixed role records."""
    if peer is None:
        raise Refused('Role record updates require a kernel-pinned peer.')
    peer.check()
    from om_admin_fam_pod import Native, run_coordinator
    from om_owner_requests import verify_sender
    from om_roles_thin import RoleRecords, settled_standing_role
    native = flow.native or Native('os')
    supplied = req.get('sender')
    if (not isinstance(supplied, dict) or set(supplied) != {'handle', 'pane'}
            or not isinstance(supplied.get('handle'), str)
            or not re.fullmatch(r'term_[A-Za-z0-9-]{1,96}', supplied['handle'])
            or (supplied['pane'] is not None and not isinstance(supplied['pane'], str))):
        message = 'Supply this caller native handle and pane; a role label grants nothing.'
        raise st.refusal_detail(Refused(message), 'sender', message)
    roles = flow.roles or RoleRecords(flow.admin.store)
    targets = [('director', None)] + [('lead', p) for p in flow.admin.registered]
    sender = None
    for role, project in targets:
        row = roles.get(role, project)
        if not row or row.get('state') != 'running':
            continue
        try:
            current = work.target_ref(row)
        except Refused:
            continue
        if current['terminal'] != supplied['handle']:
            continue
        if settled_standing_role(row):
            _verified_standing_caller(row, peer_pid=peer.pid, pane=supplied['pane'], checkpoint='sender')
            if roles.get(role, project) != row:
                raise Refused('The protected standing role changed during verification.')
            peer.check()
            return current
        if sender is None:
            sender = verify_sender(supplied, native)
        handle, _ = run_coordinator(native, current['run'])
        if sender['handle'] == current['terminal'] == handle and sender['worktreePath'] == current['worktree']:
            return current
    if sender is None and supplied['pane'] is not None:
        verify_sender(supplied, native)
    raise Refused('Caller is not a verified current role terminal.')


class DirectorCensusRefused(Refused):
    """The protected process inventory could not verify the Director."""


STANDING_OBSERVATION_SECONDS = 5
STANDING_OBSERVATION_RETRY_SECONDS = 20


def _standing_caller_observation(row, deadline, *, installer_process=None, proc=None, allow_absence=False,
                                 retry_on_timeout=False):
    from om_hermes_broker import Refusal as BrokerRefusal, standing_role_read
    from om_roles_thin import STANDING_CENSUS_TIMEOUT, RoleProblem, process_stat, standing_role_process

    installer = {'installer_process': installer_process} if installer_process is not None else {}
    process_view = {'proc': proc} if proc is not None else {}
    try:
        return standing_role_process(row, deadline=deadline, **installer, **process_view)
    except RoleProblem as problem:
        if problem.code != 'rebind_process_unverified' or problem.conflict == STANDING_CENSUS_TIMEOUT:
            raise
        cause = problem.__context__
        while cause is not None and not isinstance(cause, PermissionError):
            cause = cause.__context__
        if cause is None:
            raise
        # Retain the local denial as context if the owner observation also fails.
        timeout = (min(STANDING_OBSERVATION_SECONDS, deadline - time.monotonic())
                   if deadline is not None else STANDING_OBSERVATION_SECONDS)
        if timeout < 0.001:
            raise subprocess.TimeoutExpired('standing role observation', timeout) from None
        try:
            observed = standing_role_read(row, timeout=timeout, deadline=deadline, **installer)
        except (subprocess.TimeoutExpired, BrokerRefusal) as first_error:
            is_retryable_timeout = (
                retry_on_timeout
                and (isinstance(first_error, subprocess.TimeoutExpired)
                     or first_error.code == 'observe_timeout'
                     or (first_error.code == 'rebind_process_unverified'
                         and first_error.conflict == STANDING_CENSUS_TIMEOUT))
            )
            if not is_retryable_timeout:
                raise
            retry_timeout = (min(STANDING_OBSERVATION_RETRY_SECONDS, deadline - time.monotonic())
                             if deadline is not None else STANDING_OBSERVATION_RETRY_SECONDS)
            if retry_timeout <= timeout or retry_timeout < 0.001:
                raise
            observed = standing_role_read(row, timeout=retry_timeout, deadline=deadline, **installer)
        if observed is None:
            if deadline is not None and time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired('standing role observation', 0) from None
            if allow_absence:
                return None
            message = 'No fenced standing provider was observed.'
            raise st.refusal_detail(ValueError(message), 'standing_process_observation', message)
        process = observed['process']
        live = process_stat(process['pid'], **process_view)
        if live['uid'] != c.uidgid()[0] or live['start_ticks'] != process['start_ticks']:
            raise ValueError('The standing provider changed after the observation.')
        if deadline is not None and time.monotonic() >= deadline:
            raise subprocess.TimeoutExpired('standing role observation', 0) from None
        return observed


def _verified_standing_caller(row, *, peer_pid=None, provider=None, pane=None, deadline=None,
                              checkpoint='connector', installer_process=None):
    from om_hermes_broker import Refusal as BrokerRefusal
    from om_roles_thin import RoleProblem, descendant, standing_refusal_detail

    # Temporary admission diagnostic for #994. Log fixed proof names, never request or exception text.
    proof = 'running_on_this_boot'
    obs_started = None
    try:
        boot = st.boot_id()
        if row['state'] != 'running' or row['boot_id'] != boot:
            raise ValueError('The standing role is not running on this boot.')
        proof = 'standing_process_observation'
        obs_started = time.monotonic()
        observed = _standing_caller_observation(row, deadline or st.admission_deadline(),
                                                installer_process=installer_process,
                                                retry_on_timeout=True)
        if observed is None:
            message = 'No fenced standing provider was observed.'
            raise st.refusal_detail(ValueError(message), proof, message)
        proof = 'recorded_process'
        recorded_process = row.get('provider_process')
        if recorded_process is not None and observed['process'] != recorded_process:
            raise ValueError('The observed process differs from the recorded provider.')
        proof = 'connector_process'
        if provider is not None and observed['process'] != provider:
            raise ValueError('The connector process differs from the standing provider.')
        proof = 'peer_ancestry'
        if peer_pid is not None and not descendant(peer_pid, observed['process']['pid']):
            raise ValueError('The caller does not descend from the standing provider.')
    except (OSError, ValueError, RoleProblem, BrokerRefusal, subprocess.TimeoutExpired) as error:
        reason = error.code if isinstance(error, (RoleProblem, BrokerRefusal)) else type(error).__name__
        conflict = error.conflict if isinstance(error, (RoleProblem, BrokerRefusal)) else None
        detail = standing_refusal_detail(reason, conflict)
        suffix = ' ' + detail if detail else ''
        elapsed = (max(0.0, time.monotonic() - obs_started)
                   if proof == 'standing_process_observation' and obs_started is not None else None)
        is_timeout = (
            proof == 'standing_process_observation'
            and (isinstance(error, subprocess.TimeoutExpired) or reason == 'observe_timeout'
                 or (detail and detail.endswith(' cause=timeout')))
        )
        elapsed_suffix = f' elapsed_s={elapsed:.2f}' if is_timeout and elapsed is not None else ''
        logging.getLogger(__name__).warning(
            'om-standing-admission: role=%s checkpoint=%s proof=%s reason=%s%s%s',
            row['role'], checkpoint, proof, reason, suffix, elapsed_suffix)
        error.journal_field = checkpoint + '.' + proof
        refusal = DirectorCensusRefused if (
            row['role'] == 'director' and reason == 'rebind_process_unverified'
        ) else Refused
        release_reason = 'provider_pin_changed' if proof == 'recorded_process' else 'binding_unverified'
        message = 'The caller is not the sole live OS provider for the standing role.'
        if proof == 'standing_process_observation':
            if is_timeout:
                message = (f'The standing-role process inventory could not be verified (timeout) '
                           f'after {elapsed:.2f}s.')
                release_reason = 'process_census_timeout'
            elif reason == 'read_cleanup_unknown':
                message = (f'The standing-role process inventory timed out after {elapsed:.2f}s '
                           'and unit cleanup could not be confirmed.')
                release_reason = 'process_census_timeout'
            elif reason in ('rebind_process_unverified', 'standing_role_unverified', 'launcher_inventory_unknown'):
                message = 'The standing-role process inventory could not be verified.'
                release_reason = ('process_argv_unreadable' if detail and detail.endswith(' field=argv cause=unreadable')
                                  else 'process_census_unverified')
            elif reason in ('role_session_live_elsewhere', 'role_process_duplicate'):
                release_reason = 'provider_conflict'
        denied = refusal(message)
        denied.release_seat_reason = release_reason
        raise denied from None
    if peer_pid is not None and (not pane or pane != observed.get('pane_key')):
        logging.getLogger(__name__).warning('%s/%s: caller paneKey missing or different',
                                            row['role'], row.get('project'))
    return observed


def _flow(admin):
    return getattr(admin, '_caller_flow', None) or CallerFlow(admin)


def release_seat_admission(admin, *, peer=None, output_pipe=None):
    """Inspect the running Claude providers inside the real admission service."""
    from om_roles_thin import RecordError, RoleRecords, _route, label, process_stat, settled_standing_role

    flow = _flow(admin)
    roles = flow.roles or RoleRecords(admin.store)
    installer_process = None
    if peer is not None:
        peer.check()
        row = process_stat(peer.pid)
        installer_process = {key: row[key] for key in ('pid', 'start_ticks')}
        if output_pipe is not None:
            installer_process['output_pipe'] = output_pipe
        peer.check()

    def snapshot():
        with st.admission_lock(roles.store):
            inventory = roles.inspect_rows(include_unstarted=True)
        candidates = {}
        for row in inventory['rows']:
            pending = row.get('pending')
            if pending is not None:
                route = _route(pending.get('route')) if isinstance(pending, dict) else None
                if route is None or route['agent'] == 'claude':
                    candidates[row['role'], row.get('project')] = row
                    continue
            route = _route(row.get('effective_route'))
            if (route is None or route['agent'] == 'claude') and (
                    row['state'] in ('running', 'starting', 'unknown')
                    or row.get('retire_close') is not None or row.get('session_conflict') is not None):
                candidates[row['role'], row.get('project')] = row
        return inventory['ok'], candidates

    complete, candidates = snapshot()
    seats = []
    for (role, project), row in candidates.items():
        try:
            seat = label(role, project)
        except RecordError:
            complete = False
            continue
        if row['state'] != 'running' or not settled_standing_role(row):
            complete = False
            seats.append({'seat': seat, 'passed': False, 'reason': 'seat_unsettled'})
            continue
        verdict = {'seat': seat, 'passed': False}
        try:
            binding = recipient_binding(admin, work.target_ref(row), flow=flow)
            _native_check(admin, binding, flow=flow, installer_process=installer_process)
            if roles.get(role, project, strict=True) == row:
                verdict['passed'] = True
            else:
                verdict['reason'] = 'seat_record_changed'
        except (Refused, OSError, ValueError, KeyError, st.StoreError) as error:
            verdict['reason'] = getattr(error, 'release_seat_reason', 'binding_unverified')
        seats.append(verdict)
    complete = complete and snapshot() == (True, candidates)
    return {'ok': True, 'inventory_complete': complete, 'seats': sorted(seats, key=lambda seat: seat['seat'])}


Flow = CallerFlow


def _data(flow, locked):
    return {'tasks': {}, 'messages': {}}


def recipient_binding(admin, target, *, locked=False, flow=None):
    """Protected exact recipient for a role operation caller."""
    from om_roles_thin import RoleRecords, runtime_binding
    import om_roles_thin as om_roles
    target = work.target_ref(target)
    flow = flow or _flow(admin)
    if target['role'] in ROLE_CALLERS:
        role = work.record_role(target['role'])
        roles = flow.roles or RoleRecords(admin.store)
        row = (roles.get_locked if locked else roles.get)(role, project=target['project'])
        route = om_roles.admitted_route(row, admin.store) if row else om_roles.ROUTES.get(role)
        if (not row or row.get('state') != 'running' or work.target_ref(row) != target
                or row.get('host') != 'local' or (not row.get('incarnation') and not om_roles.settled_standing_role(row))
                or row.get('requested_route') != route or row.get('effective_route') != route):
            message = 'No exact running role and effective fixed route bind this operation recipient.'
            raise st.refusal_detail(Refused(message), None, message)
        identity = {'incarnationId': row.get('incarnation'), 'executionHostId': row['host'], 'agentIdentity': route['agent']}
        return {'role': target['role'], 'target': target, 'identity': identity,
                'runtime': runtime_binding(row), 'route': dict(route)}
    raise Refused('Only fixed running roles can call typed OS operations.')


def _native_check(admin, binding, *, flow=None, sender=None, peer=None, installer_process=None):
    from om_admin_fam_pod import Native, run_coordinator
    from om_owner_requests import verify_sender
    from om_roles_thin import RoleRecords, settled_standing_role
    flow = flow or _flow(admin)
    target = binding['target']
    native = flow.native or Native(target.get('project') or 'os')
    if peer is not None:
        peer.check()
    if binding['role'] in ROLE_CALLERS:
        roles = flow.roles or RoleRecords(admin.store)
        record = roles.get(work.record_role(target['role']), project=target['project'])
        if settled_standing_role(record):
            if (flow.role_reader(record) != target or (sender is not None and sender['handle'] != target['terminal'])
                    or binding != recipient_binding(admin, target, flow=flow)):
                raise Refused('The protected caller identity changed during verification.')
            _verified_standing_caller(record, peer_pid=peer.pid if peer is not None else None,
                                      pane=sender.get('pane') if sender is not None else None,
                                      checkpoint='current', installer_process=installer_process)
            if roles.get(record['role'], record['project']) != record:
                raise Refused('The protected standing role changed during verification.')
            if peer is not None:
                peer.check()
            return
    observed = verify_sender(sender or {'handle': target['terminal']}, native, check_pane=sender is not None)
    handle, _ = run_coordinator(native, target['run'])
    if (observed['handle'] != target['terminal'] or observed['worktreePath'] != target['worktree']
            or handle != target['terminal'] or not _bound(observed, binding['identity'])):
        raise Refused('The current native caller differs from the exact recorded operation recipient.')
    if binding['role'] in ROLE_CALLERS:
        if not record or flow.role_reader(record) != target:
            raise Refused('The operation caller route is not verified current.')
    else:
        raise Refused('Only fixed running roles can call typed OS operations.')
    if binding != recipient_binding(admin, target, flow=flow):
        raise Refused('The protected caller identity changed during native verification.')
    if peer is not None:
        peer.check()


def _request_material(row, parent):
    material = {'request': row['id'], 'parent': row.get('owner_operation'),
                'parent_plan_digest': parent.get('plan_digest'), 'project': row.get('project'),
                'task': row.get('task'), 'requirement': row.get('requirement'),
                'summary_digest': st.digest(row.get('summary')), 'routing': row.get('routing'),
                'director_request': row.get('director_request'), 'routed_from': row.get('routed_from')}
    if row.get('note') is not None or row.get('direct_route') is not None:
        material.update(note_digest=st.digest(row.get('note')), direct_route_digest=st.digest(row.get('direct_route')))
    if 'request_revision' in row or 'disposition' in row:
        material.update(request_revision=row.get('request_revision', 1), disposition=row.get('disposition', 'active'))
    return material


def _request(admin, proof, data, *, locked=False, completed=False):
    raise Refused('WorkRecords request authority was retired in R3; use a standing duty or owner confirm card.')


def _project(admin, cap, args):
    """Repository operations keep their native selector; a referenced op is re-read."""
    project = args.get('project')
    if 'repo' in args:
        project = args['repo'].removeprefix(c.OWNER + '/')
    selected = args.get('resume') or args.get('op')
    if selected:
        old = admin.store.read(selected)
        selected_project = (old.get('args') or {}).get('project')
        if not selected_project or project is not None and project != selected_project:
            raise Refused('The referenced operation has no matching exact repository scope.')
        project = selected_project
    if not project:
        raise Refused('The typed operation needs its exact repository selector.')
    return project


SINGLE_SEAT_RESTART_COOLDOWN_SECONDS = 600


def _cardless_restart_available(admin, args, *, operation=None, locked=False) -> bool:
    """Enforce one-at-a-time and 10-minute per-seat cooldown for cardless single-seat restarts; fail closed."""
    from om_roles_thin import RoleRecords, _stamp

    current_op_id = operation.get('id') if isinstance(operation, dict) else None
    target = args['targets'][0]
    now = time.time()
    try:
        ops = admin.store.list(strict=True)
    except (OSError, ValueError, st.StoreError):
        return False
    for prior in ops:
        if current_op_id is not None and prior.get('id') == current_op_id:
            continue
        if prior.get('capability') != 'dev.roles.switch':
            continue
        prior_targets = (prior.get('args') or {}).get('targets')
        if not isinstance(prior_targets, list) or not any(
                isinstance(t, dict) and t.get('action') == 'restart' for t in prior_targets):
            continue
        if prior.get('state') not in st.TERMINAL:
            return False
        if target in prior_targets and st.may_have_effect(prior):
            when = _stamp(prior.get('updated_at')) or _stamp(prior.get('created_at'))
            if when is None or now - when < SINGLE_SEAT_RESTART_COOLDOWN_SECONDS:
                return False
    try:
        records = RoleRecords(admin.store)
        row = (records.get_locked if locked else records.get)('lead', target['project'], strict=True)
    except (OSError, ValueError, st.StoreError):
        return False
    if isinstance(row, dict):
        for entry in row.get('runtime_history') or ():
            if isinstance(entry, dict) and entry.get('kind') == 'restart':
                if current_op_id is not None and entry.get('operation') == current_op_id:
                    continue
                when = _stamp(entry.get('observed_at'))
                if when is None or now - when < SINGLE_SEAT_RESTART_COOLDOWN_SECONDS:
                    return False
    return True


def _scope(admin, cap, args, proof, row=None, *, data=None, operation=None, locked=False):
    caller, authority = proof['caller'], proof['authority']
    role, target = caller['role'], caller['target']
    if cap.id not in PUBLIC or not cap.implemented or cap.status == 'deferred':
        raise Refused('This row is owner-only, a private continuation or outside the typed caller contract.')
    if role not in CALLER_ROLES:
        raise Refused('caller_role_unknown: this caller role has no typed-operation rules; nothing was admitted.')
    if cap.id == 'dev.roles.switch' and role != 'director':
        raise Refused('director_scope_refused: only the registered Director can call the typed role switch.')
    if role == 'director':
        if authority.get('duty') == DIRECTOR_READ_DUTY:
            return _director_scope(admin, cap, args, authority, data)
        if cap.id not in CLAUDE_DIRECTOR_ROWS:
            raise Refused('director_scope_refused: the Director calls only its enumerated host and record rows; '
                          'nothing was admitted.')
    duty = authority.get('duty')
    if duty:
        if duty == GITHUB_LABEL_DELETE_DUTY and set(authority) == {'duty'}:
            allowed = (cap.id == GITHUB_LABEL_DELETE and role == 'lead'
                       and _project(admin, cap, args) == target['project'])
        elif duty == 'director-status-sweep' and set(authority) == {'duty'}:
            allowed = role in DIRECTORS and cap.id in DIRECTOR_SWEEP and cap.cls == 'O' and not args
        elif duty == DIRECTOR_DUTY and set(authority) == {'duty'}:
            cardless_restart = (decisions.is_single_seat_restart(cap.id, args)
                                and st.single_seat_restart_on(admin.state())
                                and _cardless_restart_available(admin, args, operation=operation, locked=locked))
            allowed = (role == 'director' and cap.id in CLAUDE_DIRECTOR_HOST
                       and (decisions.confirm_row(cap.id, args) is None or cardless_restart))
        elif duty == 'one-off-record-read' and set(authority) == {'duty', 'project', 'task'}:
            allowed = (role == 'one-off' and authority['project'] == target['project']
                and authority['task'] == caller['runtime']['task'] and cap.id in ONE_OFF_READ
                and (args == {} if cap.id == 'admin.capabilities' else
                     args == {'project': authority['project'], 'task': authority['task']} if cap.id == 'work.decisions' else
                     args == {'project': authority['project']}))
        else:
            allowed = False
        if not allowed:
            if (duty == DIRECTOR_DUTY and set(authority) == {'duty'} and role == 'director'
                    and cap.id in CLAUDE_DIRECTOR_HOST):
                listed = decisions.confirm_row(cap.id, args)
                if listed is not None and listed[1] is not None:
                    raise Refused(
                        'That enumerated standing duty does not authorize this caller, operation and exact scope. '
                        "This operation needs j3w1's approval: request a confirmation card with authority.card."
                    )
            raise Refused('That enumerated standing duty does not authorize this caller, operation and exact scope.')
        return
    if row is None:
        raise Refused('A typed caller needs its exact routed owner-request authority.')
    request_project = row.get('project')
    if role == 'lead' and request_project != target['project']:
        raise Refused('A lead acts only for its own repository request.')
    if role in DIRECTORS and (row['target']['role'] != role or request_project is not None):
        raise Refused('The Director handles a host-wide or cross-project owner request.')
    if role == 'one-off' and (row.get('routed_from') is None or request_project != target['project']
            or row.get('task') != caller['runtime']['task']):
        raise Refused('An Analyst acts only for its own recorded project-less job.')
    if cap.id in HOST:
        if role not in DIRECTORS:
            raise Refused('Only the Director calls host-wide typed operations under an owner request.')
    elif cap.id in REPOSITORY:
        project = _project(admin, cap, args)
        if role != 'lead' or project != target['project']:
            raise Refused('Only the exact repository lead calls this repository operation.')
        if request_project != project:
            raise Refused('The operation repository differs from its routed owner request.')
        selected_task = args.get('task') or args.get('exact_task')
        if selected_task and row.get('task') and selected_task != row['task']:
            raise Refused('The operation task differs from its routed owner request.')
    elif role == 'lead':
        if 'project' in args and args['project'] != target['project']:
            raise Refused('The record read names another repository.')
        if cap.id == 'dev.roles.status' and (args.get('role') != 'lead' or args.get('project') != target['project']):
            raise Refused('A lead reads only its own role record.')
    elif role == 'one-off' and 'project' in args and args['project'] != target['project']:
        raise Refused('The project-less job cannot select another repository.')


def _director_scope(admin, cap, args, authority, data):
    """The Director's read duty, in its exact no-argument or own-role shape; everything else refuses."""
    allowed = False
    if (cap.cls == 'O' and 'request' not in authority
            and authority.get('duty') == DIRECTOR_READ_DUTY and set(authority) == {'duty'}):
        allowed = (cap.id in ('admin.capabilities', 'work.overview') and args == {}
                   or cap.id == 'dev.roles.status' and args == {'role': 'director'})
    if not allowed:
        raise Refused('director_scope_refused: the Director reads only its enumerated record rows, '
                      'by its standing duty and exact scope.')


def validate_binding(admin, op, *, locked=False, native=False, flow=None):
    """Reused by admission and existing effect boundaries; locked calls read records only."""
    proof = op.get('verified_caller')
    if not isinstance(proof, dict) or proof.get('schema') != SCHEMA:
        raise Refused('No protected typed caller binding is recorded.')
    cap = caps.get(op['capability'])
    flow = flow or _flow(admin)
    # Only the installed front claims this bit, after validating this exact caller
    # against the delivered request again. The admitted effect may end that caller.
    authority = proof['authority']
    self_park = cap.id == 'dev.roles.park' and op.get('args') == {'role': 'director'}
    detached_exit = (op.get('front_claimed') is True and proof['caller']['role'] == 'director'
                     and (cap.id == 'dev.roles.switch' and set(authority) == {'request'}
                          or self_park and (set(authority) == {'request'} or authority == {'duty': DIRECTOR_DUTY})))
    if detached_exit and self_park:
        from om_roles_thin import RoleRecords, runtime_binding
        records = flow.roles or RoleRecords(admin.store)
        target = (records.get_locked if locked else records.get)('director')
        caller = proof['caller']
        if (not target or runtime_binding(target) != caller['runtime']
                or target.get('effective_route') != caller['route'] or target.get('requested_route') != caller['route']):
            raise Refused('The Director targeted by this park differs from its admitted caller incarnation.')
    if native and not detached_exit:
        if locked:
            raise Refused('Native caller checks must run outside the admin store lock.')
        if 'request' in proof['authority']:
            flow.reconcile_requests(proof['authority']['request'])  # only this source-bound request
        _native_check(admin, proof['caller'], flow=flow)
    admin._gate(cap)
    if op.get('epoch') != proof['epoch'] or proof['epoch'] != admin.state().get('epoch') or op.get('cancel'):
        raise Refused('The typed caller operation belongs to a stopped or cancelled admission.')
    if op.get('source') != proof['source']:
        raise Refused('The operation source differs from its protected caller authority.')
    if not detached_exit and proof['caller'] != recipient_binding(admin, proof['caller']['target'], locked=locked,
                                                                flow=flow):
        raise Refused('The saved caller incarnation, route, Run or worktree changed.')
    data = _data(flow, locked)
    row = _request(admin, proof, data, locked=locked) if 'request' in proof['authority'] else None
    _scope(admin, cap, op['args'], proof, row, data=data, operation=op, locked=locked)


def create_unique(admin, proposal, *, peer=None):
    """The ordinary store identity algorithm, with authority checked in that same leaf lock."""
    validate_binding(admin, proposal, native=True)
    if peer is not None:
        peer.check()
    for prior in admin.store.list(strict=True):
        if (prior.get('state') == 'planned' and prior.get('capability') == proposal['capability']
                and prior.get('args') == proposal['args']
                and (prior.get('verified_caller') or {}).get('authority') == proposal['verified_caller']['authority']):
            admin._end_stranded(prior)
    with admin.store.lock():
        validate_binding(admin, proposal, locked=True)
        if peer is not None:
            peer.check()
        proof = proposal['verified_caller']
        # A resumed/replaced role has another requester scope. That never turns
        # an already-pending owner action into a fresh operation or upgrades its
        # saved caller. The existing attempt is a result-only response.
        for prior in admin.store.list(strict=True):
            saved = prior.get('verified_caller')
            if (not isinstance(saved, dict) or saved == proof or saved.get('authority') != proof['authority']
                    or prior.get('capability') != proposal['capability']):
                continue
            same_ref = prior.get('client_ref') == proposal.get('client_ref')
            switch_retry = prior['capability'] == 'dev.roles.switch' and same_ref
            if prior.get('args') != proposal['args']:
                if switch_retry:
                    raise st.RequestConflict('The switch client_ref already binds another batch.')
                continue
            pending = prior.get('state') not in st.TERMINAL
            effected = st.may_have_effect(prior) and (proposal.get('once') or same_ref)
            if pending or effected or switch_retry:
                return prior, False
        existing = admin.store._find_request_locked(proposal)
        if existing is not None:
            if existing.get('verified_caller') != proposal['verified_caller']:
                raise Refused('The existing attempt has another caller or source binding; no authority was upgraded.')
            return existing, False
        op = admin.store._create_locked(proposal)
    admin.store.publish()
    return op, True


def caller_authority(ctx, capability, args, *, role=None):
    """Pure protected planner accessor, or None for an ordinary internal/owner row.

    Admin supplies ``ctx['verified_caller']`` on initial planning and replans;
    it also persists that exact proof as ``operation['verified_caller']``.
    A present but invalid proof refuses rather than falling back to an owner
    lane. The context is installed-root code, never a public request field.
    Native liveness is checked separately by admission and effect_binding.
    """
    from om_admin import Admin
    from om_admin_families import PlanError
    try:
        proof = ctx.get('verified_caller')
        operation = None
        if ctx.get('operation_id'):
            operation = ctx['store'].read(ctx['operation_id'])
            saved = operation.get('verified_caller')
            if proof is not None and proof != saved:
                raise Refused('Planner caller context differs from the admitted operation.')
            proof = saved
        if proof is None:
            return None
        admin = Admin(ctx['store'], registered=ctx['projects'])
        proposal = operation or {'capability': capability, 'args': args, 'epoch': proof['epoch'],
                                 'source': proof['source'], 'verified_caller': proof}
        if proposal.get('capability') != capability or proposal.get('args') != args:
            raise Refused('Planner caller context names another typed operation or arguments.')
        validate_binding(admin, proposal)
        if role is not None and proof['caller']['role'] not in ((role,) if isinstance(role, str) else role):
            raise Refused('This planner requires its exact verified '
                          + (role if isinstance(role, str) else ' or '.join(role)) + ' caller.')
        return copy.deepcopy(proof)
    except (ValueError, KeyError, OSError) as error:
        raise PlanError('caller_binding', str(error)[:300]) from None


def _source(admin, row, cap):
    raise Refused('WorkRecords handover sources were retired in R3.')


_OP_SHOW_LIST_ROOTS = (
    ('result',),
    ('work_result',),
    ('role_result',),
    ('maintenance',),
    ('pod',),
    ('quota_result',),
    ('op', 'role_result'),
)


def _reply_bytes(result) -> int:
    return len((json.dumps({'ok': True, 'result': result}) + '\n').encode())


def _iter_result_lists(value, prefix):
    if isinstance(value, list):
        yield prefix, value
        for i, item in enumerate(value):
            yield from _iter_result_lists(item, f'{prefix}[{i}]')
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _iter_result_lists(v, f'{prefix}.{k}')


def _walk_root(mapping, keys):
    cur = mapping
    for key in keys:
        if not isinstance(cur, dict) or key not in cur:
            return None
        cur = cur[key]
    return cur


_FIT_MAX_LIST_STEPS = 64


def _set_root(mapping, keys, value):
    cur = mapping
    for key in keys[:-1]:
        if not isinstance(cur, dict) or key not in cur:
            return False
        cur = cur[key]
    if not isinstance(cur, dict) or keys[-1] not in cur:
        return False
    cur[keys[-1]] = value
    return True


def _fit_operation_reply(reply: dict, op_id: str, *, limit: int | None = None) -> dict:
    """Shorten lists inside payload sub-fields when an operation.show reply exceeds the peer limit.

    Bounded to a fixed number of steps so large multi-list records never stall the admin service; if still over
    budget after list halving, replaces the largest remaining payload fields with a short read-on-host note.
    Never alters top-level state, error, message, or next_step."""
    import om_admin
    budget = om_admin.REPLY_LIMIT if limit is None else int(limit)
    if _reply_bytes(reply) <= budget:
        return reply
    out = copy.deepcopy(reply)
    hint_cmd = f'sudo omctl host admin show {op_id} --json'
    shortened: dict[str, tuple[int, int]] = {}
    for _ in range(_FIT_MAX_LIST_STEPS):
        if _reply_bytes(out) <= budget:
            break
        candidates = []
        for keys in _OP_SHOW_LIST_ROOTS:
            target = _walk_root(out, keys)
            if target is not None:
                for path, lst in _iter_result_lists(target, '.'.join(keys)):
                    if lst:
                        candidates.append((len(json.dumps(lst).encode()), path, lst))
        if not candidates:
            break
        candidates.sort(key=lambda item: item[0], reverse=True)
        _, path, lst = candidates[0]
        orig_len = shortened[path][0] if path in shortened else len(lst)
        del lst[len(lst) // 2:]
        shortened[path] = (orig_len, orig_len - len(lst))
        total_omitted = sum(omitted for _, omitted in shortened.values())
        out['truncated'] = True
        out['omitted_items'] = total_omitted
        out['truncated_lists'] = [
            {'path': p, 'kept': orig - omitted, 'omitted': omitted, 'total': orig}
            for p, (orig, omitted) in sorted(shortened.items())
        ]
        out['full_record_hint'] = (
            f'Shortened {total_omitted} list item(s) to fit the reply limit; '
            f'read the full record on the host with: {hint_cmd}'
        )
    omitted_fields: list[str] = []
    if _reply_bytes(out) > budget:
        for _ in range(len(_OP_SHOW_LIST_ROOTS)):
            if _reply_bytes(out) <= budget:
                break
            root_candidates = []
            for keys in _OP_SHOW_LIST_ROOTS:
                name = '.'.join(keys)
                if name in omitted_fields:
                    continue
                target = _walk_root(out, keys)
                if target is not None:
                    root_candidates.append((len(json.dumps(target).encode()), keys, name))
            if not root_candidates:
                break
            root_candidates.sort(key=lambda item: item[0], reverse=True)
            _, keys, name = root_candidates[0]
            _set_root(out, keys, {'omitted': True, 'hint': f'Left out to fit the reply limit; read it with: {hint_cmd}'})
            omitted_fields.append(name)
            out['truncated'] = True
            out['omitted_fields'] = sorted(omitted_fields)
            out['full_record_hint'] = (
                f'Left out {len(omitted_fields)} payload field(s) to fit the reply limit; '
                f'read the full record on the host with: {hint_cmd}'
            )
    while _reply_bytes(out) > budget and len(out.get('truncated_lists') or ()) > 1:
        out['truncated_lists'] = out['truncated_lists'][:len(out['truncated_lists']) // 2]
        out['truncated_list_count'] = len(shortened)
    if _reply_bytes(out) > budget and out.get('truncated_lists'):
        out['truncated_lists'] = []
        out['truncated_list_count'] = len(shortened)
    return out


def _read(admin, op):
    """Historical result-only view: never re-enter a family front or replay a native effect."""
    reply = admin.duplicate(op)
    for key in ('work_result', 'role_result', 'maintenance', 'pod', 'quota_result'):
        if key in op:
            reply[key] = op[key]
    return reply


def _card_thread(role, target):
    return {'project': target['project'], 'route': 'standalone',
            'task': 'Director' if role == 'director' else target['project'] + ' lead'}


def _card_reference(cap_id, args):
    return 'confirm:' + cap_id + ':' + st.digest(args)[7:23]


def _card_decision_value(cap_id, args, effect, reason, target, card_binding, *, sealed_plan=None):
    return {'type': 'confirm', 'capability': cap_id, 'args': args, 'effect': effect, 'reason': reason,
            'proposer': dict(target), 'binding': card_binding,
            **({'plan_digest': sealed_plan} if sealed_plan is not None else {})}


def _prior_bound_card_row(rows, cap_id, args, client_ref, role, project):
    """Return the matching prior bound confirmation card row for this proposer and revision, or None."""
    for existing in rows:
        if (existing.get('kind') != 'decision' or existing.get('decision_origin') != 'owner-card'
                or existing['card'].get('status') == 'preparing'):
            continue
        old = existing.get('decision') or {}
        proposer = old.get('proposer') or {}
        if (old.get('capability') == cap_id and existing.get('revision') == client_ref
                and proposer.get('role') == role and proposer.get('project') == project):
            if old.get('args') != args:
                raise Refused('This client_ref already binds another confirmation card.')
            return existing
    return None


def _card_proposal_state(state):
    return 'waiting_card' if state == 'open' else 'card_' + str(state)


def propose_card(admin, cap, args, reason, client_ref, binding, sender, peer, *, flow=None):
    """A verified role agent asks j3w1 for one listed operation on a confirm card (OS status, flow A).

    Nothing is admitted and no authority is recorded here. Root writes ONE decision row of type `confirm`, sealed
    over the exact capability and validated args, root's own effect text and the agent's quoted reason; the relay
    shows it as a card. Only j3w1's Approve tap admits the operation, in om_admin.Admin.admit_card, which reads
    every fact below again. `binding` is the caller operation_internal just verified natively.

    Who may ask: the Director for every listed operation, a lead for its own repository's unknown
    operation. The Hermes Director, Analysts,
    coordinators, workers and plain tabs cannot propose cards. What may be asked: exactly what
    om_decisions.confirm_row lists. At most three cards wait at once.

    The dry plan and the settlement preview can wait. So the caller is verified natively again after them, and
    the card is written only if, with the store lock held, the protected role record still gives exactly this
    binding, the connector is still the pinned peer and administration still runs in the epoch this call began in."""
    import om_admin
    from om_owner_requests import Requests
    role, target = binding['role'], binding['target']
    flow = flow or _flow(admin)
    epoch = admin.state().get('epoch')
    if role not in decisions.CONFIRM_PROPOSERS:
        raise Refused('card_proposer: only the Director or a repository lead proposes a confirmation card; '
                      'nothing was asked.')
    listed = decisions.confirm_row(cap.id, args)
    if listed is None or listed[1] is None or not cap.implemented:
        raise Refused('card_not_listed: this operation is not on the confirmation-card list; nothing was asked.')
    if role == 'lead' and cap.id != 'admin.resolve':
        raise Refused('card_scope: a lead proposes only the settlement of its own repository\'s operation.')

    requests = Requests(admin.store, clock=admin.wall)

    def prior_switch_card(rows):
        for existing in rows:
            old = existing.get('decision') or {}
            proposer = old.get('proposer') or {}
            if (old.get('capability') == cap.id and existing.get('revision') == client_ref
                    and proposer.get('role') == role and proposer.get('project') == target['project']):
                if old.get('args') != args:
                    raise Refused('The switch client_ref already binds another batch.')
                return old
        return None

    def prior_ship_card(rows):
        for existing in rows:
            if not decisions.is_ship_confirm(existing):
                continue
            old = existing.get('decision') or {}
            proposer = old.get('proposer') or {}
            if (existing.get('revision') == client_ref
                    and proposer.get('role') == role and proposer.get('project') == target['project']):
                if old.get('args') != args:
                    raise Refused('The release ship client_ref already binds another candidate.')
                return old
        return None

    def prior_bound_card(rows):
        existing = _prior_bound_card_row(rows, cap.id, args, client_ref, role, target['project'])
        return existing['decision'] if existing is not None else None

    settled, prior_switch = None, None
    is_drain_card = decisions.is_drain_operation(cap.id, args)
    sealed_plan, reserved = None, None

    def value_for(card_binding):
        return _card_decision_value(cap.id, args, listed[1], reason, target, card_binding, sealed_plan=sealed_plan)

    def still_bound():
        # Requests.create calls this with the store lock held, before it reads or writes a row. Records only.
        state = admin.state()
        if (state.get('mode') != 'normal' or state.get('epoch') != epoch
                or recipient_binding(admin, target, locked=True, flow=flow) != binding):
            raise Refused('card_proposer: the asking role, its session or administration changed while the card '
                          'was prepared; nothing was asked.')
        if cap.id == 'dev.roles.switch':
            prior = prior_switch_card(requests._rows())
            if prior is None and switch_card_targets(admin.store, args) != settled:
                raise Refused('A target role binding changed while the switch card was prepared.')
        if cap.id == decisions.SHIP_CAPABILITY:
            prior_ship_card(requests._rows())
        if cap.id == GITHUB_LABEL_DELETE:
            admin.github_label_card_scope(args, locked=True)
        peer.check()
    identity = binding['identity']
    observed = {'handle': target['terminal'], 'incarnationId': identity['incarnationId'],
                'worktreePath': target['worktree'], 'executionHostId': identity['executionHostId'],
                'agentIdentity': identity['agentIdentity']}
    ship_card = cap.id == decisions.SHIP_CAPABILITY
    # One card per exact operation and proposing role: the same operation asked again (a new client_ref, or the
    # role's next incarnation) supersedes the older card; the same client_ref returns its card.
    def create_card(value, *, reserve=False):
        return requests.create(
            thread=_card_thread(role, target),
            source={'kind': 'orca', 'supplied': sender, 'observed': observed},
            kind='question' if ship_card else 'decision', decision=value,
            reference=_card_reference(cap.id, args), revision=client_ref, question='confirm',
            options=decisions.SHIP_OPTIONS if ship_card else ['Approve', 'Decline'],
            expires_in_s=listed[0], epoch=epoch, _before_write=still_bound, _reserve_document=reserve)

    preflight_notices = []
    try:
        admin._gate(cap)
        if cap.id == GITHUB_LABEL_DELETE:
            admin.github_label_card_scope(args)
        if cap.id == 'admin.resolve':
            settled = admin.card_settlement(args)[1]
            if role == 'lead' and om_admin.operation_project(admin.store.read(args['op'])) != target['project']:
                raise Refused('card_scope: a lead proposes only the settlement of its own repository\'s operation.')
        elif cap.id == decisions.SHIP_CAPABILITY:
            import om_admin_fam_dev as dev
            from om_admin_families import PlanError
            with admin.store.lock():
                prior_ship = prior_ship_card(requests._rows())
            if prior_ship is not None:
                settled = prior_ship['binding']
            else:
                try:
                    settled = dev.ship_proposal_binding(args['sha'])
                except PlanError as error:
                    raise om_admin.Refusal(error.code, str(error)) from None
        elif is_drain_card:
            import om_orca_maintenance as om
            with admin.store.lock():
                prior_drain = prior_bound_card(requests._rows())
            if prior_drain is not None:
                settled = prior_drain["binding"]
                sealed_plan = prior_drain.get("plan_digest")
            else:
                # The proof of idle seats and the session list must describe the same snapshot.
                @functools.cache
                def card_census():
                    return om.drain_census(store=admin.store, include_endpoints=cap.id == 'dev.system.maintain')

                if cap.id == 'dev.system.maintain' and args.get('reboot') is True:
                    import om_maintenance_inputs
                    try:
                        saved_plan = om_maintenance_inputs.load_plan(args['plan_digest'])['plan']
                    except (OSError, ValueError) as error:
                        raise om_admin.Refusal('plan_changed', str(error)) from None
                    pre = om.preflight_drain_window(admin.store, plan=saved_plan, native=getattr(flow, 'native', None),
                                                    census=card_census)
                    if not pre.get('ok'):
                        raise om_admin.Refusal("drain_preflight", "; ".join(b["detail"] for b in pre["blockers"][:4]))
                    preflight_notices = list(pre.get('notices') or ())
                try:
                    settled = om.drain_card_binding(card_census())
                except om.DrainCensusError as error:
                    raise om_admin.Refusal("drain_census_unreliable", str(error)) from None
                if settled["down"]:
                    raise om_admin.Refusal("drain_census_unreliable", "Orca is down. A DRAINED card requires a live invocation.")
                inactive = [n['label'] for n in preflight_notices if n['code'] == 'seat_inactive']
                if inactive:
                    settled['inactive_seats'] = inactive
                sealed_plan = om_admin.plan_digest(admin.plan(cap, args, drain_binding=settled))
        elif cap.id == "dev.config.replace":
            import om_admin_fam_owner as owner_fam
            import om_delivery
            import om_release
            from om_admin_exec import StepError

            with admin.store.lock():
                prior_replace = prior_bound_card(requests._rows())
            if prior_replace is not None:
                settled = prior_replace["binding"]
                sealed_plan = prior_replace.get("plan_digest")
            else:
                try:
                    plan_data = om_release.replace_plan_data("dev")
                except ValueError as error:
                    raise om_admin.Refusal("replace_plan", str(error)) from None
                diff_bytes = plan_data["diff_bytes"]
                diff_hex = plan_data["diff_sha256"][7:]
                filename = om_delivery.filename("ce-replace-" + diff_hex[:12] + ".diff")
                settled = {k: plan_data[k] for k in ("diff_sha256", "entries", "live_effects", "installed_commit")}
                settled["document"] = {"filename": filename, "sha256": diff_hex, "size": len(diff_bytes),
                                       "message_id": 10**16 - 1, "file_unique_id": "pending", "file_size": len(diff_bytes)}
                sealed_plan = om_admin.plan_digest(admin.plan(cap, args, replace_binding=settled))
                att_dir = admin.store.root / "replace-attachments"
                rev_key = hashlib.sha256((str(epoch) + ":" + client_ref).encode("utf-8")).hexdigest()[:32]
                paths = [att_dir / ("rev-" + rev_key + ".json"),
                         att_dir / ("diff-" + str(epoch) + "-" + diff_hex[:32] + ".json")]
                base = {"epoch": epoch, "client_ref": client_ref, "diff_sha256": plan_data["diff_sha256"],
                        "sha256": diff_hex, "size": len(diff_bytes), "filename": filename}

                def existing_document():
                    receipt = None
                    for path in paths:
                        try:
                            record = st.read_json(path, strict=True)
                        except FileNotFoundError:
                            continue
                        if not isinstance(record, dict) or record.get("state") not in ("sending", "unknown", "sent", "failed"):
                            raise om_admin.Refusal("diff_delivery", "The REPLACE attachment record is unreadable.")
                        if any(record.get(k) != base[k] for k in ("epoch", "diff_sha256", "size", "filename")):
                            raise om_admin.Refusal("diff_delivery", "The attachment record binds another REPLACE diff.")
                        if record["state"] in ("sending", "unknown"):
                            raise om_admin.Refusal("diff_delivery", "The previous REPLACE upload is "
                                                   + record["state"] + ". Check Telegram before retrying.")
                        if record["state"] == "sent":
                            doc = record.get("document")
                            decisions.validate(value_for({**settled, "document": doc}))
                            if receipt is not None and doc != receipt:
                                raise om_admin.Refusal("diff_delivery", "The REPLACE attachment receipts disagree.")
                            receipt = doc
                    return receipt

                def record_document(state, receipt=None):
                    att_dir.mkdir(mode=0o700, exist_ok=True)
                    record = {**base, "state": state, "at": admin.wall(), "document": receipt}
                    for path in reversed(paths):
                        st.write_atomic(path, st.canonical(record))

                _native_check(admin, binding, flow=flow, sender=sender, peer=peer)
                requests.expire()
                with admin.store.lock():
                    existing_document()
                reserved = create_card(value_for(settled), reserve=True)
                if reserved["state"] != "open" or reserved["card"]["status"] != "preparing":
                    raise om_admin.Refusal("diff_delivery", "The REPLACE card reservation is inactive.")
                with admin.store.lock():
                    still_bound()
                    current = requests._read(reserved["id"])
                    if not requests._document_reserved(current, reserved):
                        raise om_admin.Refusal("diff_delivery", "The REPLACE card reservation changed.")
                    receipt = existing_document()
                    if receipt is None:
                        record_document("sending")
                if receipt is None:
                    try:
                        uploaded = owner_fam.deliver_document_bytes(
                            diff_bytes, filename, dedupe_key="replace-diff:" + str(epoch) + ":" + diff_hex[:32],
                            caption="Exact diff for REPLACE confirmation card (" + plan_data["diff_sha256"] + ")",
                            control=getattr(admin, "relay_document", None), require_receipt=True,
                        )
                        receipt = {k: uploaded[k] for k in settled["document"]}
                        decisions.validate(value_for({**settled, "document": receipt}))
                    except StepError as error:
                        with admin.store.lock():
                            record_document("failed" if error.definite else "unknown")
                        raise om_admin.Refusal("diff_delivery", str(error)) from None
                    except BaseException:
                        with admin.store.lock():
                            record_document("unknown")
                        raise
                    with admin.store.lock():
                        record_document("sent", receipt)
                settled = {**settled, "document": receipt}
        else:
            # One dry plan, bound to nothing: j3w1 never sees a card whose operation cannot start now. The
            # executor plans again at admission and before each effect.
            admin.plan(cap, args)
            if cap.id == 'dev.roles.switch':
                from om_roles_thin import switch_card_targets
                with admin.store.lock():
                    prior_switch = prior_switch_card(requests._rows())
                    settled = prior_switch['binding'] if prior_switch else switch_card_targets(admin.store, args)
                if settled is None and not prior_switch:
                    raise Refused('The switch card needs an exact saved binding for every target.')

        value = value_for(settled)
        decisions.validate(value)
        _native_check(admin, binding, flow=flow, sender=sender, peer=peer)     # the plan above may have waited
        requests.expire()
        # No epoch sweep: the service retires old epochs with the current one. still_bound refuses stale proposals.
        row = (requests.finalize_document(reserved, value, check=still_bound)
               if reserved is not None else create_card(value))
        reserved = None
    except om_admin.Refusal as refused:
        raise Refused(str(refused)[:300] if refused.code == 'card_settlement' else
                      'card_plan: ' + str(refused)[:280]) from None
    finally:
        if reserved is not None:
            requests.retire_document(reserved)
    try:                                 # recorded first; the relay's own tick is the backstop
        admin.relay({'v': 1, 'op': 'owner.requests.refresh'})
    except (OSError, ValueError):
        pass
    return {'card': row['id'], 'state': _card_proposal_state(row['state']),
            'expires_at': row['expires_at'],
            **({'notices': preflight_notices} if preflight_notices else {}),
            **{key: row[name] for key, name in (('operation', 'confirm_operation'), ('refused', 'confirm_refused'))
               if name in row}}


def card_proposer(admin, op, binding) -> bool:
    """Whether this verified caller holds the role seat that proposed the card behind an `owner-card` operation.

    Read only, for operation.show. The seat (role and project), not the incarnation: the cards for an Orca
    restart end the very session that asked, and its successor must be able to read the result."""
    from om_owner_requests import Requests
    source = op.get('source') or {}
    if (op.get('initiator') or {}).get('kind') != 'owner-card' or source.get('kind') != 'owner-card':
        return False
    try:
        row = Requests(admin.store, clock=admin.wall).get(source.get('id'))
    except (OSError, ValueError):
        return False
    proposer = (row.get('decision') or {}).get('proposer') or {}
    return (row.get('confirm_operation') == op.get('id') and binding['role'] in decisions.CONFIRM_PROPOSERS
            and proposer.get('role') == binding['role'] and proposer.get('project') == binding['target']['project'])


def switch_successor(admin, op, binding):
    """Readback of a Director's own park or switch may follow its positively ended holder."""
    from om_roles_thin import RoleRecords, run_terminal_exited
    prior = (op.get('verified_caller') or {}).get('caller') or {}
    target, old = binding['target'], prior.get('target') or {}
    capability, args = op.get('capability'), op.get('args') or {}
    targets_director = (capability == 'dev.roles.park' and args == {'role': 'director'}
                        or capability == 'dev.roles.switch'
                        and any(item['role'] == 'director' for item in args['targets']))
    if (not targets_director or binding['role'] != 'director'
            or prior.get('role') != binding['role'] or old.get('run') != target['run']):
        return False
    current = RoleRecords(admin.store).get('director')
    return bool(current and run_terminal_exited(current, old['run'], old.get('terminal')))


def _check_coordinator_peer(process, peer):
    from om_roles_thin import descendant, process_stat

    peer.check()
    pid = process['pid']
    observed = process_stat(pid)
    if (observed['start_ticks'] != process['start_ticks'] or observed['uid'] != peer.uid
            or not descendant(peer.pid, pid) or process_stat(pid) != observed):
        raise Refused('This connector does not descend from the verified coordinator.')
    peer.check()


def _operation_capabilities(binding):
    visible = (CLAUDE_DIRECTOR_ROWS | {GITHUB_LABEL_DELETE} if binding['role'] == 'director' else
               REPOSITORY | REQUEST_SCOPED
               if binding['role'] == 'lead'
               else REQUEST_SCOPED if binding['role'] == 'one-off' else frozenset())
    return {'ok': True, 'capabilities': [cap.describe() for cap in caps.CAPABILITIES if cap.id in visible]}


def release_lead_capabilities(admin, run):
    """The root release job reads the original lead's capabilities through the native binding check."""
    from om_admin_fam_pod import Native, run_coordinator
    from om_owner_requests import verify_sender
    from om_roles_thin import RoleRecords

    if os.geteuid() != 0:
        raise Refused('Only the root release job may read back its lead binding.')
    flow = _flow(admin)
    roles = flow.roles or RoleRecords(admin.store)
    lead = roles.get('lead', 'os', strict=True)
    if not lead or lead.get('run') != run:
        raise Refused('The os lead no longer owns the Run that started the release job.')
    binding = recipient_binding(admin, work.target_ref(lead), flow=flow)
    _native_check(admin, binding, flow=flow)
    native = flow.native or Native('os')
    sender = verify_sender({'handle': lead['terminal']}, native, check_pane=False)
    handle, _ = run_coordinator(native, run)
    if (handle != lead['terminal'] or sender['worktreePath'] != lead['worktree']
            or sender['agentIdentity'] != binding['identity']['agentIdentity']
            or (lead.get('incarnation') and sender['incarnationId'] != lead['incarnation'])):
        raise Refused('The installed capability check could not verify the original lead pane and Run.')
    return _operation_capabilities(binding)


def operation_internal(admin, req, who, peer=None, *, flow=None):
    if who.get('kind') != 'orca-question' or peer is None or req.get('v') != 1:
        raise Refused('Typed operations require the existing kernel-pinned native caller endpoint.')
    action = req.get('op')
    required = {'v', 'op', 'sender'}
    if action == 'operation.request':
        st.checked_refusal_keys(req, required | {'capability', 'args', 'client_ref', 'authority'},
                               {'ephemeral'})
    elif action == 'operation.show':
        st.checked_refusal_keys(req, required | {'id'})
    elif action == 'operation.capabilities':
        st.checked_refusal_keys(req, required)
    else:
        raise Refused('Unknown typed-operation endpoint action.')
    flow = flow or _flow(admin)
    authority = req.get('authority')
    hint = {'sender': req['sender']}
    if action == 'operation.request':
        with st.refusal_field('authority'):
            if (not isinstance(authority, dict) or not authority
                    or sum(key in authority for key in ('request', 'duty', 'card')) != 1):
                raise Refused('Supply one recorded request, one enumerated own standing duty, or a card with your '
                              'one-line reason; never a source or role claim.')
            if 'request' in authority:
                if set(authority) != {'request'} or not isinstance(authority['request'], str):
                    raise Refused('Owner-request authority names one exact protected handover.')
                hint['id'] = authority['request']
            elif 'card' in authority:
                if set(authority) != {'card'}:
                    raise Refused('A card authority holds only your one-line reason.')
            else:
                hint['args'] = {k: authority[k] for k in ('project', 'task') if k in authority}
    elif action == 'operation.show':
        with st.refusal_field('id'):
            old = admin.store.read(req['id'])
        proof = old.get('verified_caller') or {}
        hint['args'] = {k: (proof.get('caller') or {}).get('target', {}).get(k) for k in ('project',)}
        hint['args']['task'] = ((proof.get('caller') or {}).get('runtime') or {}).get('task')
    with st.refusal_field('sender'):
        target = _role_sender(flow, hint, peer)
    with st.refusal_field('caller_binding'):
        binding = recipient_binding(admin, target, flow=flow)
        _native_check(admin, binding, flow=flow, sender=req['sender'], peer=peer)
    if action == 'operation.capabilities':
        return _operation_capabilities(binding)
    if action == 'operation.show':
        if ((old.get('verified_caller') or {}).get('caller') != binding and not card_proposer(admin, old, binding)
                and not switch_successor(admin, old, binding)):
            raise Refused('That operation belongs to another exact caller; no result was returned.')
        return {'ok': True, 'result': _fit_operation_reply(_read(admin, old), old['id'])}
    admin.refresh_policy()
    with st.refusal_field('capability'):
        if not isinstance(req['capability'], str):
            raise Refused('Name one existing typed OS operation.')
        cap = caps.get(req['capability'])
    with st.refusal_field('args'):
        args = cap.validate(req['args'], admin.ctx)
    with st.refusal_field('ephemeral'):
        ephemeral = cap.ephemeral_values(req.get('ephemeral'), args)
    with st.refusal_field('client_ref'):
        if not isinstance(req['client_ref'], str) or not caps.CLIENT_REF.fullmatch(req['client_ref']):
            raise Refused('Name this intended operation with its stable client_ref.')
    if 'card' in authority:
        return {'ok': True, 'result': propose_card(admin, cap, args, authority['card'], req['client_ref'], binding,
                                                   req['sender'], peer, flow=flow)}
    if ('request' in authority and cap.id == decisions.SHIP_CAPABILITY
            and re.fullmatch(r'oq-[0-9a-f]{24}', authority['request'])):
        if binding['role'] != 'director':
            raise Refused('director_scope_refused: only the registered Director can request a ship release install.')
        if set(args) != {'sha'} or not isinstance(args.get('sha'), str) or decisions._SHA.fullmatch(args['sha']) is None:
            raise Refused('ship_args: a ship release install requires only the exact merged 40-hex commit sha; '
                          'implicit latest main and check overrides are refused.')
        result = admin.admit_ship_card(authority['request'], args, binding=binding, sender=req['sender'],
                                       peer=peer, flow=flow)
        return {'ok': True, 'result': result}
    state = admin.state()
    client_ref = req['client_ref']
    proof = {'schema': SCHEMA, 'caller': binding, 'authority': copy.deepcopy(authority), 'epoch': state['epoch']}
    if 'request' in authority:
        row = _data(flow, False)['messages'].get(authority['request'])
        if not row or not row.get('owner_operation'):
            raise Refused('No protected handover with an admitted owner operation exists.')
        parent = admin.store.read(row['owner_operation'])
        proof['source'] = parent.get('source')
        proof['request_binding'] = _request_material(row, parent)
        _request(admin, proof, _data(flow, False))
        _scope(admin, cap, args, proof, row)
        proof['source'] = _source(admin, row, cap)
    else:
        proof['source'] = {'kind': 'monitor', 'by': authority.get('duty')}
        _scope(admin, cap, args, proof)
    proposal = {'capability': cap.id, 'args': args, 'epoch': proof['epoch'], 'source': proof['source'],
                'verified_caller': proof}
    # Source and native attribution are blocking reads. Re-read protected scope,
    # recipient and stop AFTER all of them before admission can create an intent.
    with st.refusal_field('caller_binding'):
        validate_binding(admin, proposal, native=True, flow=flow)
        peer.check()
    with st.refusal_field('admission'):
        result = admin._admit(cap, args, {'kind': 'typed-caller', 'peer': 'typed-caller',
            'scope': st.digest(binding)}, proof['source'], client_ref, ephemeral,
            verified_caller=proof, caller_peer=peer)
    admitted = (result.get('op') or {}).get('id')
    if result.get('run') == 'front':
        # Reuse the SAME family/legacy reader the broker used. This is fixed
        # installed code; no action name, principal or argv comes from the CLI.
        from om_hermes_broker import run_admitted
        result = run_admitted(admin, cap.id, args, {'kind': 'typed-caller'}, result, peer=peer)
    # Watch (#403) mails the requester the result only when this reply is not already the final answer. The operation's
    # `watch` key: absent, never marked; True, its result is owed to the requester; False, Watch has queued that mail.
    # It is written only while absent, by the first admission or by an exact retry of one cut off before this line,
    # so a retry never rewrites a marked operation (#365: an admitted operation is not re-bound).
    current = admin.store.read(admitted) if admitted else {'watch': None}
    if 'watch' not in current and current['state'] not in st.TERMINAL:
        admin.store.update(admitted, lambda op: op.setdefault('watch', True) if op['state'] not in st.TERMINAL else None)
    return {'ok': True, 'result': result}
