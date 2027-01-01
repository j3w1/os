"""Read-only seat recovery report (`omctl tasks roles report [--json]`).

Reads standing role records, one complete local Orca terminal and worktree
snapshot in one runtime, full `run-show` checks per recorded Run, active Orca
workers, the configured Pod open-objectives index, and validated Lab Analyst
`.analyst` records keyed by workspace instance. Makes no writes, no mailbox
sends, no pane closes, and no seat starts. Sidebar placement and naming checks
live in `omctl projects check` (`ce_project_contract.py`), not here.
"""
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime
import json
import os
import pathlib
import re
import sys
import time

import ce_admin_fam_pod as pod_fam
import ce_admin_store as st
import ce_agents
import ce_coordinator_launch as coord
import ce_core as c
import ce_orca_maintenance as maint
import ce_orca_restart as restart
import ce_pod_reads
import ce_roles_thin as roles

SCHEMA = 'ce-seat-report/v1'
TEMPORARY_SCHEMA = 'ce-temporary-rules/v1'
POD_MODELS_SCHEMA = 'pod-models/v1'
EXCEPTION_ROLES = ('director', 'coordinator', 'analyst')
MAX_SEAT_EXCEPTIONS = 128
_SEAT_ID_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}\Z')
_EXACT_ISSUE_RE = re.compile(
    r'([a-z0-9][a-z0-9-]{0,38})/([a-z0-9][a-z0-9._-]{0,79})#([1-9][0-9]{0,8})\Z',
    re.ASCII | re.IGNORECASE,
)
_POD_TEMPORARY_REQUIRED = frozenset({'kind', 'what', 'scope', 'why', 'who', 'since', 'until'})
_POD_TEMPORARY_ALLOWED = _POD_TEMPORARY_REQUIRED | {'name', 'ttl'}
_POD_OVERLAY_KINDS = frozenset({'profile', 'review-family'})
STATUSES = ('BACK', 'DRIFTED', 'OWED', 'DUPLICATE', 'TWIN', 'HELD', 'CLOSED', 'UNKNOWN')
ENDED_RUN_STATES = frozenset({'completed', 'cancelled', 'canceled', 'ended', 'failed', 'closed', 'retired'})
ENDED_RUN_STAMPS = ('ended_at', 'endedAt', 'closed_at', 'closedAt', 'retired_at', 'retiredAt')
_SEAT_KEYS = (
    'reason', 'detail', 'project', 'worktree', 'workspace_id', 'workspace_instance_id',
    'objective', 'run', 'run_state', 'run_holder', 'run_generation', 'record_state',
    'handle', 'incarnation', 'pane_key', 'owner', 'winner', 'route', 'next_step', 'command',
    'stalled', 'unread_mail_count', 'oldest_unread_minutes', 'unread_mail',
)
STALLED_MAIL_MINUTES = 15


def _same_path(a, b) -> bool:
    return bool(a) and bool(b) and os.path.normpath(str(a)) == os.path.normpath(str(b))


def _norm_path(value) -> str | None:
    return os.path.normpath(str(value)) if isinstance(value, str) and value else None


def _seat(kind: str, seat: str, label: str, status: str, **kw) -> dict:
    row = {'kind': kind, 'seat': seat, 'label': label, 'status': status}
    for key in _SEAT_KEYS:
        val = kw.get(key)
        row[key] = dict(val) if key == 'route' and isinstance(val, dict) else val
    row['siblings'] = list(kw.get('siblings') or ())
    row['handles'] = list(kw.get('handles') or ())
    row['conflicts'] = [dict(item) if isinstance(item, dict) else item for item in (kw.get('conflicts') or ())]
    return row


class _NativeGuard:
    """Stops every subsequent native read once bounded observation cleanup is unproved."""

    def __init__(self, native):
        self.native, self.halted, self.detail = native, False, None
        self.terminal_frame = None

    def orca(self, *words, **kwargs) -> dict:
        from ce_hermes_broker import ReadCleanupUnknown
        if self.halted:
            return {'ok': False, 'code': 'read_cleanup_unknown', 'message': self.detail or 'Native reads halted.'}
        try:
            reply = self.native.orca(*words, **dict(kwargs, bounded_read=True))
            if words[:2] == ('terminal', 'list'):
                self.terminal_frame = reply
            return reply
        except ReadCleanupUnknown as exc:
            self.halted, self.detail = True, str(exc)
            return {'ok': False, 'code': 'read_cleanup_unknown', 'message': self.detail}

    def pod_objectives(self) -> list:
        from ce_hermes_broker import ReadCleanupUnknown
        if self.halted:
            raise ce_pod_reads.Problem('read_cleanup_unknown', self.detail or 'Native reads halted.')
        try:
            return self.native.pod_objectives()
        except ReadCleanupUnknown as exc:
            self.halted, self.detail = True, str(exc)
            raise ce_pod_reads.Problem('read_cleanup_unknown', self.detail) from None

    def call(self, argv, *, timeout=15, bounded_read=True):
        from ce_hermes_broker import ReadCleanupUnknown
        if self.halted:
            return None, b'', b'ReadCleanupUnknown'
        try:
            return self.native.call(argv, write=False, timeout=timeout, bounded_read=bounded_read)
        except ReadCleanupUnknown as exc:
            self.halted, self.detail = True, str(exc)
            return None, b'', b'ReadCleanupUnknown'


def _terminal_pane_key(tab: dict) -> tuple[str | None, bool]:
    pk = f"{tab['tab']}:{tab['leaf']}" if tab.get('tab') and tab.get('leaf') else None
    raw_pk = tab.get('pane_key')
    if raw_pk is not None and (not isinstance(raw_pk, str) or pk is None or raw_pk != pk):
        return None, False
    return pk, True


def _terminal_endpoint_incarnation(tab: dict) -> str | None:
    inc = tab.get('incarnation_id')
    if not (isinstance(inc, str) and inc):
        return None
    pty = tab.get('pty_id')
    return f'{pty}:{inc}' if isinstance(pty, str) and pty else inc


def _has_role_session_evidence(row: dict, route: dict) -> tuple[bool, str | None]:
    if route.get('agent') not in ('claude', 'codex'):
        return False, 'unsupported_route'
    session = row.get('provider_session')
    if not (isinstance(session, str) and roles.UUID_RE.fullmatch(session)):
        return False, 'session_missing'
    obs = row.get('session_observation')
    if obs is None:
        return False, 'session_unobserved'
    if (isinstance(obs, dict) and obs.get('id') == session and isinstance(obs.get('source'), str) and obs['source']
            and obs.get('terminal') == row.get('terminal') and obs.get('incarnation') == row.get('incarnation')):
        return True, None
    return False, 'session_observation_mismatch'


def _run_entry(state: str, code: str | None = None, runtime: str | None = None, *,
               holder: str | None = None, generation: int | None = None, pane_key: str | None = None) -> dict:
    return {'state': state, 'code': code, 'runtime': runtime, 'coordinator_handle': holder,
            'generation': generation, 'pane_key': pane_key}


def _read_run(guard: _NativeGuard, run_id: str, expected_runtime: str | None, cache: dict) -> dict:
    if run_id in cache:
        return cache[run_id]

    def done(info: dict) -> dict:
        cache[run_id] = info
        return info

    reply = guard.orca('orchestration', 'run-show', '--environment', 'local', '--id', run_id, full_only=True)
    if not isinstance(reply, dict):
        return done(_run_entry('unreadable', 'orca_unavailable'))
    if reply.get('code') == 'read_cleanup_unknown':
        return done(_run_entry('unreadable', 'read_cleanup_unknown'))
    run_rt = pod_fam._reply_runtime(reply)
    if not run_rt:
        # Orca outages have no verified runtime. Keep the reason without inferring Run absence.
        if reply.get('outage') is True and reply.get('code') in pod_fam.OUTAGE:
            return done(_run_entry('unreadable', reply['code']))
        return done(_run_entry('unreadable', 'run_runtime_missing'))
    if expected_runtime is not None and run_rt != expected_runtime:
        return done(_run_entry('mixed_runtime', 'mixed_runtime', run_rt))
    if not reply.get('ok'):
        code = str(reply.get('code') or 'run_unreadable')
        return done(_run_entry('ended', 'run_not_found', run_rt) if code == 'run_not_found'
                    else _run_entry('unreadable', code, run_rt))
    run = (reply.get('result') or {}).get('run')
    if not isinstance(run, dict) or run.get('id') != run_id:
        return done(_run_entry('unreadable', 'orca_contract', run_rt))
    if (str(run.get('status') or '').lower() in ENDED_RUN_STATES
            or str(run.get('state') or '').lower() in ENDED_RUN_STATES
            or any(isinstance(run.get(k), str) and run.get(k).strip() for k in ENDED_RUN_STAMPS)):
        gen = run.get('consumer_generation')
        return done(_run_entry('ended', 'run_ended', run_rt, generation=gen if type(gen) is int and gen >= 0 else None))
    if 'coordinator_handle' not in run:
        return done(_run_entry('unreadable', 'run_holder_missing', run_rt))
    holder = run['coordinator_handle']
    if holder is not None and not (isinstance(holder, str) and roles.HANDLE.fullmatch(holder)):
        return done(_run_entry('unreadable', 'run_holder_invalid', run_rt))
    if 'legacy' not in run or type(run['legacy']) not in (int, bool):
        return done(_run_entry('unreadable', 'run_legacy_missing', run_rt))
    if run['legacy'] not in (False, 0):
        return done(_run_entry('unreadable', 'run_legacy', run_rt))
    gen = run.get('consumer_generation')
    if 'consumer_generation' not in run or type(gen) is not int or gen < 0:
        return done(_run_entry('unreadable', 'run_generation_missing', run_rt))
    raw_pk = run.get('coordinator_pane_key')
    if raw_pk is not None and (not isinstance(raw_pk, str) or not raw_pk.strip()):
        return done(_run_entry('unreadable', 'run_pane_key_invalid', run_rt))
    if holder is None and raw_pk is not None:
        return done(_run_entry('unreadable', 'run_pane_key_conflict', run_rt))
    return done(_run_entry('live', None, run_rt, holder=holder, generation=gen, pane_key=raw_pk))


def _read_current_run(guard: _NativeGuard, handle: str, run_id: str, expected_runtime: str | None):
    """Whether the seat's terminal is on this Run, as a roles.RunView; None when Orca did not say."""
    reply = guard.orca('orchestration', 'run-current', '--environment', 'local', '--from', handle, full_only=True)
    return roles.current_run_view(reply, run_id, expected_runtime) if isinstance(reply, dict) else None


LIVE_WORKER_TERMINAL_STATES = ('active', 'reclaimable', 'retained', 'release_pending', 'release_unknown')


def _active_workers_by_handle(guard: _NativeGuard, expected_runtime: str) -> tuple[dict | None, str | None]:
    """Same-runtime live workers (active plus non-released live terminals) via Orca paging, failing closed."""
    page_error: list[str | None] = [None]
    counts: dict | None = None

    def read(*words):
        nonlocal counts
        reply = guard.orca(*words, full_only=True)
        if not isinstance(reply, dict) or not reply.get('ok'):
            page_error[0] = str((reply or {}).get('code') or 'worker_list_unavailable')
            return reply if isinstance(reply, dict) else {'ok': False, 'code': page_error[0], 'message': page_error[0]}
        rt = pod_fam._reply_runtime(reply)
        if not rt or rt != expected_runtime:
            page_error[0] = 'mixed_runtime' if rt else 'worker_runtime_missing'
            return {'ok': False, 'code': page_error[0], 'message': page_error[0]}
        if counts is None and '--terminal-state' in words:
            idx = words.index('--terminal-state')
            if idx + 1 < len(words) and words[idx + 1] == 'active':
                raw_counts = (reply.get('result') or {}).get('counts')
                if isinstance(raw_counts, dict):
                    counts = raw_counts
        return reply

    rows, _ = maint._pages(
        read, ('orchestration', 'worker-list', '--environment', 'local', '--terminal-state', 'active'),
        'workers', limit=100, pages=200,
    )
    if rows is None:
        return None, page_error[0] or 'worker_list_incomplete'
    if isinstance(counts, dict):
        for state in LIVE_WORKER_TERMINAL_STATES[1:]:
            if type(counts.get(state)) is int and counts[state] > 0:
                extra_rows, _ = maint._pages(
                    read, ('orchestration', 'worker-list', '--environment', 'local', '--terminal-state', state),
                    'workers', limit=100, pages=200,
                )
                if extra_rows is None:
                    return None, page_error[0] or 'worker_list_incomplete'
                rows.extend(extra_rows)

    by_handle: dict[str, list[tuple[str | None, str | None]]] = {}
    unverified_worktrees: set[str] = set()
    old: list[dict] = []
    for row in rows:
        raw_res = row.get('resource')
        res = raw_res if isinstance(raw_res, dict) else {}
        handles = [row[k] for k in ('agentTerminalHandle', 'terminalHandle', 'terminal_handle', 'terminal')
                   if row.get(k) is not None] + ([res['terminalHandle']] if res.get('terminalHandle') is not None else [])
        if (raw_res is None and row.get('terminalState') is None and not handles
                and (row.get('dispatchStatus'), row.get('workerState')) in (
                    ('completed', 'succeeded'), ('completed', 'unsupervised'),
                    ('failed', 'failed'), ('failed', 'stopped'), ('failed', 'abandoned'))):
            continue
        if (row.get('terminalState') not in LIVE_WORKER_TERMINAL_STATES
                and row.get('dispatchStatus') not in ('dispatched', 'running', 'active')):
            continue
        if res.get('endpointId') is not None and res['endpointId'] != expected_runtime:
            # A worker of an earlier Orca start in a reply of this one. Its handle names no tab any more: say so, go on.
            if (row.get('terminalState') == 'active'
                    or row.get('dispatchStatus') in ('dispatched', 'running', 'active')):
                old.append({'handle': res.get('terminalHandle') or row.get('agentTerminalHandle'),
                            'worktree_id': res.get('worktreeId'), 'run': row.get('runId')})
            continue
        valid_h = {h for h in handles if isinstance(h, str) and roles.HANDLE.fullmatch(h)}
        proj = row.get('projection')
        ws = proj.get('workspace') if isinstance(proj, dict) else None
        raw_ws = [res.get('worktreeId'), ws.get('id') if isinstance(ws, dict) else None]
        ws_ids = {wid for wid in raw_ws if isinstance(wid, str) and wid}
        ws_ok = len(ws_ids) <= 1 and all(wid is None or (isinstance(wid, str) and wid in ws_ids) for wid in raw_ws)
        raw_inc = res.get('endpointIncarnation')
        w_inc = raw_inc if isinstance(raw_inc, str) and raw_inc else None
        inc_ok = raw_inc is None or w_inc is not None
        run_id = row.get('runId')
        if (len(valid_h) == 1 and all(isinstance(h, str) and h in valid_h for h in handles)
                and (raw_res is None or isinstance(raw_res, dict))
                and isinstance(run_id, str) and roles.RUN.fullmatch(run_id) and ws_ok and inc_ok):
            entry = (next(iter(ws_ids), None), w_inc)
            bucket = by_handle.setdefault(next(iter(valid_h)), [])
            if entry not in bucket:
                bucket.append(entry)
            continue
        scopes = {wid for wid in ws_ids if '::/' in wid}
        if len(scopes) == 1 and ws_ok:
            unverified_worktrees.add(next(iter(scopes)))
            continue
        return None, 'worker_scope_unverified'
    return {'by_handle': by_handle, 'unverified_worktrees': unverified_worktrees, 'old': old}, None


def _classify_live_tabs(kind: str, seat_id: str, label: str, agent_tabs: list[dict],
                        winner_tab: dict | None, run_meta: dict, *,
                        rec_handle: str | None = None, rec_inc: str | None = None) -> dict | None:
    if not agent_tabs:
        return None
    if run_meta.get('run_holder') is not None and run_meta['run_holder'] != rec_handle:
        return _seat(kind, seat_id, label, 'UNKNOWN', reason='run_holder_mismatch',
                     handles=[t['handle'] for t in agent_tabs],
                     next_step='Run holder conflicts with recorded seat identity; inspect in Orca.', **run_meta)
    if len(agent_tabs) >= 2:
        winner = winner_tab['handle'] if winner_tab else None
        return _seat(kind, seat_id, label, 'DUPLICATE',
                     reason='duplicate_with_winner' if winner else 'duplicate_no_winner',
                     handle=winner, incarnation=winner_tab['incarnation_id'] if winner_tab else None,
                     winner=winner, siblings=[t['handle'] for t in agent_tabs if t is not winner_tab],
                     handles=[t['handle'] for t in agent_tabs],
                     next_step='Inspect handles in Orca; do not close blind.', **run_meta)
    tab = agent_tabs[0]
    if winner_tab is not None:
        return _seat(kind, seat_id, label, 'BACK', handle=tab['handle'],
                     incarnation=tab['incarnation_id'], handles=[tab['handle']], **run_meta)
    same_pane = bool(rec_handle and rec_inc and tab['handle'] == rec_handle and tab['incarnation_id'] == rec_inc)
    return _seat(kind, seat_id, label, 'HELD',
                 reason='run_holder_mismatch' if same_pane else 'reopened_or_unverified_tab',
                 handles=[tab['handle']],
                 next_step='Inspect tab identity and Run holder in Orca; do not close blind.', **run_meta)


def _parked_run_observation(row, run_reader, term_problem):
    """Read once before any tab, process or pending-operation decision."""
    run_id = row.get('run')
    if term_problem:
        info = _run_entry('unreadable', term_problem)
    elif not isinstance(run_id, str) or not roles.RUN.fullmatch(run_id):
        info = _run_entry('unreadable', 'run_missing_in_record')
    else:
        info = run_reader(run_id)
    state, holder = info['state'], info['coordinator_handle']
    if state == 'live':
        detail = (f'Another tab ({holder}) holds the retained Run.' if holder and holder != row.get('terminal')
                  else 'Retained Run exists.')
    elif state == 'ended':
        detail = ('Retained Run is gone (run_not_found).' if info['code'] == 'run_not_found'
                  else f"Retained Run ended ({info['code'] or 'run_ended'}).")
    else:
        detail = f"Retained Run state is unknown ({info['code'] or state})."
    return info, detail


def _interrupted_role_hint(row):
    if row.get('pending'):
        return 'Inspect pending operation before taking recovery action.'
    return 'Inspect the uncertain retirement before recovering this role.'


def _classify_role(row: dict, terminals, all_handles: set[str], inv_problem: str | None, run_reader,
                   registered_projects) -> dict:
    role, project = row['role'], row.get('project') or 'os'
    seat_id = 'director' if role == 'director' else f'lead:{project}'
    try:
        label = roles.label(role, project)
    except roles.RecordError as exc:
        return _seat(role, seat_id, f'role lead-{project}.json', 'UNKNOWN',
                     reason='role_identity_invalid', detail=str(exc), project=project)
    if role == 'lead':
        if registered_projects is None:
            return _seat(role, seat_id, label, 'UNKNOWN', reason='lead_registry_unavailable',
                         detail='The OS repository registry could not be verified.', project=project)
        if project not in registered_projects:
            return _seat(role, seat_id, label, 'UNKNOWN', reason='lead_project_unregistered',
                         detail='Lead project is absent from the OS repository registry.', project=project)
    wt, rec_state = _norm_path(row.get('worktree')), row.get('state')
    rec_handle = row.get('terminal') if isinstance(row.get('terminal'), str) else None
    rec_inc = row.get('incarnation') if isinstance(row.get('incarnation'), str) else None
    rec_run = row.get('run') if isinstance(row.get('run'), str) and roles.RUN.fullmatch(row['run']) else None
    rec_gen = row.get('run_generation') if type(row.get('run_generation')) is int else None
    route = roles.admitted_route(row)
    common = dict(project=project, worktree=wt, run=rec_run, record_state=rec_state, route=route)
    if terminals is None:
        return _seat(role, seat_id, label, 'UNKNOWN', reason=inv_problem or 'terminal_inventory_unavailable', **common)

    wt_connected = [t for t in terminals if t['connected'] and _same_path(t['worktree'], wt)]
    agent_tabs = [t for t in wt_connected if t['agent']]
    shell_tabs = [t for t in wt_connected if not t['agent']]
    all_wt_handles = [t['handle'] for t in wt_connected]
    reconcile_cmd = ('sudo omctl tasks roles director reconcile apply --json' if role == 'director'
                     else f'sudo omctl tasks roles lead {project} reconcile apply --json')
    rec_absent = bool(rec_handle and rec_handle not in all_handles)
    if row.get('pending'):
        return _seat(role, seat_id, label, 'HELD', reason='operation_pending', handles=all_wt_handles,
                     next_step=_interrupted_role_hint(row), **common)
    if row.get('retire_close'):
        return _seat(role, seat_id, label, 'HELD', reason='retirement_unverified', handles=all_wt_handles,
                     next_step=_interrupted_role_hint(row), **common)
    if rec_state in ('parked', 'retired'):
        if len(agent_tabs) >= 2:
            return _seat(role, seat_id, label, 'DUPLICATE', reason=f'unexpected_tabs_in_{rec_state}_role',
                         siblings=[t['handle'] for t in agent_tabs], handles=all_wt_handles,
                         next_step='Inspect handles in Orca; do not close blind.', **common)
        if rec_state == 'retired' and len(agent_tabs) == 1 and rec_absent and rec_run:
            return _seat(role, seat_id, label, 'HELD', reason='retired_role_live_tab',
                         handles=all_wt_handles, command=reconcile_cmd,
                         next_step=f'Recorded pane {rec_handle} no longer exists (record retired); run: {reconcile_cmd}',
                         **common)
        if wt_connected:
            return _seat(role, seat_id, label, 'HELD', reason=f'unexpected_tab_in_{rec_state}_role',
                         handles=all_wt_handles, next_step='Inspect unexpected tab in Orca.', **common)
        return _seat(role, seat_id, label, 'HELD', reason=f'role_{rec_state}', **common)
    if not rec_run:
        return _seat(role, seat_id, label, 'UNKNOWN', reason='run_missing_in_record', handles=all_wt_handles, **common)

    run_info = run_reader(rec_run)
    run_meta = dict(common, run_state=run_info['state'], run_holder=run_info['coordinator_handle'],
                    run_generation=run_info['generation'])
    if run_info['state'] in ('unreadable', 'mixed_runtime'):
        return _seat(role, seat_id, label, 'UNKNOWN', reason=run_info['code'] or 'run_unreadable',
                     handles=all_wt_handles, **run_meta)
    if run_info['state'] == 'ended':
        missing_lead_run = role == 'lead' and run_info['code'] == 'run_not_found'
        reason = 'rebind_native_unavailable' if missing_lead_run else (run_info['code'] or 'run_ended')
        detail = 'Orca returned run_not_found for the retained Run.' if missing_lead_run else None
        if len(agent_tabs) >= 2:
            return _seat(role, seat_id, label, 'DUPLICATE', reason=reason, detail=detail,
                         siblings=[t['handle'] for t in agent_tabs], handles=all_wt_handles,
                         next_step='Inspect handles in Orca; retained Run ended.', **run_meta)
        if missing_lead_run:
            return _seat(role, seat_id, label, 'UNKNOWN', reason=reason, detail=detail, handles=all_wt_handles,
                         next_step='The authorized operator inspects the missing Run before recovery.', **run_meta)
        return _seat(role, seat_id, label, 'HELD', reason=reason,
                     handles=all_wt_handles, next_step='Retained Run ended; hold for explicit decision.', **run_meta)
    holder, run_pk = run_info['coordinator_handle'], run_info['pane_key']
    for tab in terminals:
        if not tab['connected']:
            continue
        pk, pk_ok = _terminal_pane_key(tab)
        if _same_path(tab['worktree'], wt) and not pk_ok:
            return _seat(role, seat_id, label, 'UNKNOWN', reason='terminal_pane_mismatch', handles=all_wt_handles, **run_meta)
        if rec_handle and rec_inc and tab['handle'] == rec_handle and tab['incarnation_id'] != rec_inc:
            return _seat(role, seat_id, label, 'UNKNOWN', reason='incarnation_conflict',
                         handles=all_wt_handles or [tab['handle']], **run_meta)
        if holder and tab['handle'] == holder and run_pk is not None and (not pk_ok or pk != run_pk):
            return _seat(role, seat_id, label, 'UNKNOWN', reason='run_pane_key_mismatch',
                         handles=all_wt_handles or [tab['handle']], **run_meta)

    winner = next((t for t in agent_tabs if rec_handle and rec_inc and t['handle'] == rec_handle
                   and t['incarnation_id'] == rec_inc and not t['orphaned'] and holder == rec_handle
                   and (run_pk is None or _terminal_pane_key(t)[0] == run_pk)), None)

    if rec_gen is not None and run_info['generation'] != rec_gen:
        if (rec_absent and run_info['generation'] > rec_gen and len(agent_tabs) == 1
                and not agent_tabs[0]['orphaned']
                and holder in (None, rec_handle, agent_tabs[0]['handle'])):
            return _seat(role, seat_id, label, 'HELD', reason='reopened_or_unverified_tab',
                         handles=[agent_tabs[0]['handle']], command=reconcile_cmd,
                         next_step=f'Recorded pane {rec_handle} no longer exists (Run generation ahead); run: {reconcile_cmd}',
                         **run_meta)
        same_pane_rebound = (rec_state == 'running' and winner is not None and run_info['generation'] > rec_gen)
        if not same_pane_rebound and not (rec_absent and run_info['generation'] > rec_gen and not agent_tabs and shell_tabs):
            return _seat(role, seat_id, label, 'UNKNOWN', reason='run_generation_mismatch', handles=all_wt_handles, **run_meta)
    if (winner is None and len(agent_tabs) == 1 and not agent_tabs[0]['orphaned'] and rec_absent
            and holder in (None, rec_handle, agent_tabs[0]['handle'])):
        return _seat(role, seat_id, label, 'HELD', reason='reopened_or_unverified_tab',
                     handles=[agent_tabs[0]['handle']], command=reconcile_cmd,
                     next_step=f'Recorded pane {rec_handle} no longer exists; run: {reconcile_cmd}', **run_meta)
    live_res = _classify_live_tabs(role, seat_id, label, agent_tabs, winner, run_meta,
                                   rec_handle=rec_handle, rec_inc=rec_inc)
    if live_res is not None:
        return live_res
    if shell_tabs:
        if rec_absent:
            shell_step = (
                f'Recorded pane {rec_handle} no longer exists (shell open); run: '
                'director_launch=$(sudo omctl tasks roles director relaunch-in-pane apply) && eval "$director_launch"'
                if role == 'director'
                else f'Recorded pane {rec_handle} no longer exists (shell open); close the idle shell tab, then run: '
                     f'sudo omctl tasks roles lead {project} bring-back apply --json'
            )
            return _seat(role, seat_id, label, 'HELD', reason='unresolved_worktree_occupant',
                         handles=[t['handle'] for t in shell_tabs], next_step=shell_step, **run_meta)
        return _seat(role, seat_id, label, 'HELD', reason='unresolved_worktree_occupant',
                     handles=[t['handle'] for t in shell_tabs],
                     next_step='Connected shell or unresolved occupant in role worktree; inspect before recovery.', **run_meta)
    if holder is not None:
        if holder != rec_handle:
            return _seat(role, seat_id, label, 'UNKNOWN', reason='run_holder_mismatch',
                         handles=[holder] if holder in all_handles else [],
                         next_step='Run holder differs from recorded terminal; inspect before recovery.', **run_meta)
        if holder in all_handles:
            return _seat(role, seat_id, label, 'HELD', reason='run_holder_live', handles=[holder],
                         next_step='Run holder is still present in Orca; inspect before recovery.', **run_meta)

    has_session, sess_reason = _has_role_session_evidence(row, route)
    if not has_session:
        return _seat(role, seat_id, label, 'HELD', reason=sess_reason,
                     next_step='Provider session is unobserved or unproved; hold for inspection.', **run_meta)
    cmd = ('sudo omctl tasks roles director bring-back apply --json' if role == 'director'
           else f'sudo omctl tasks roles lead {project} bring-back apply --json')
    actor = 'Authorized operator' if role == 'director' else 'Director'
    prefix = f'Recorded pane {rec_handle} no longer exists. ' if rec_absent else ''
    return _seat(role, seat_id, label, 'OWED', command=cmd, next_step=f'{prefix}{actor} runs: {cmd}', **run_meta)


def _coordinator_placement(obj: ce_pod_reads.Row, project: str, ws: dict, worktrees: list[dict]) -> list | None:
    """Verify the direct launch placement from the complete native worktree list."""
    try:
        path_project, _ = coord.direct_worktree(obj.worktree)
        if (path_project != project or not coord._is_registered_repo(project)
                or ws['path'] != obj.worktree or not ws['repo_id'] or ws['is_main'] is not False
                or ws['id'] != f"{ws['repo_id']}::{ws['path']}"
                or not obj.branch or not isinstance(ws['branch'], str)
                or ws['branch'].removeprefix('refs/heads/') != obj.branch.removeprefix('refs/heads/')
                or not coord._valid_instance_id(ws['instance_id'])
                or sum(w['id'] == ws['id'] or w['instance_id'] == ws['instance_id'] for w in worktrees) != 1):
            return None
        parent_id, parent_instance = ws['parent_worktree_id'], None
        if parent_id is not None:
            parents = [w for w in worktrees if w['id'] == parent_id]
            if (len(parents) != 1 or parents[0] is ws or parents[0]['host_id'] != 'local'
                    or parents[0]['is_archived'] or not coord._valid_instance_id(parents[0]['instance_id'])):
                return None
            parent_instance = parents[0]['instance_id']
        expected = (ws['id'], ws['instance_id'], parent_id, parent_instance)
        raw = ws['raw']
        for key, normalize in (('lineage', coord._normalize_native_lineage),
                               ('workspaceLineage', coord._normalize_native_workspace_lineage)):
            if raw.get(key) is not None and normalize(raw[key]) != expected:
                return None
        for key, value in (('worktreeId', ws['id']), ('parentWorktreeInstanceId', parent_instance)):
            if raw.get(key) is not None and raw[key] != value:
                return None
        return list(expected[1:])
    except (ValueError, TypeError, coord.Refused):
        return None


def _coordinator_identity(tab: dict, term: dict, ws: dict, placement: list, pane: str) -> tuple[dict | None, str | None]:
    if any(token != ws['instance_id'] for token in tab['instance_tokens']):
        return None, 'terminal_workspace_instance_mismatch'
    if (tab['worktree_id'] != ws['id'] or tab['worktree'] != ws['path']
            or tab['repo_id'] not in (None, ws['repo_id'])
            or (tab['is_main'] is not None and tab['is_main'] is not False)
            or (tab['branch'] is not None and (not isinstance(tab['branch'], str)
                or tab['branch'].removeprefix('refs/heads/') != ws['branch'].removeprefix('refs/heads/')))):
        return None, 'terminal_workspace_mismatch'
    # The existing reader needs the uncoerced host and orphaned fields from the same frame.
    if coord.read_coordinator_launch(term, placement) is None:
        return None, 'live_coordinator_launch_unproved'
    return {'handle': tab['handle'], 'pane_key': pane, 'incarnation': tab['incarnation_id']}, None


_parse_mail_timestamp = c.parse_mail_timestamp


def _peek_coordinator_unread_mail(guard: _NativeGuard, run_id: str | None, handle: str | None = None, *,
                                  now: float | None = None,
                                  stalled_minutes: int = STALLED_MAIL_MINUTES) -> dict:
    """Read-only peek of unread Run mail; returns stalled=True when unread mail age >= stalled_minutes.

    A read that fails is `unreadable`: it never says that there is no mail. `handle` is the tab that holds the Run:
    outside that tab's folder Orca answers only when it is named."""
    empty = {'stalled': False, 'unread_mail_count': 0, 'oldest_unread_minutes': None}
    unreadable = dict(empty, unread_mail_count=None, unreadable=True)
    if not isinstance(run_id, str) or not run_id or guard is None:
        return empty
    try:
        reply = guard.orca(
            'orchestration', 'check', '--environment', 'local', '--run', run_id,
            *(('--terminal', handle) if handle else ()), '--peek', full_only=True,
        )
    except Exception:
        return unreadable
    if not isinstance(reply, dict) or not reply.get('ok'):
        return unreadable
    res = reply.get('result') if isinstance(reply.get('result'), dict) else {}
    msgs = res.get('messages')
    if not isinstance(msgs, list):
        return unreadable
    if not msgs:
        return empty
    now_ts = time.time() if now is None else float(now)
    oldest_age = None
    for msg in msgs:
        if not isinstance(msg, dict):
            continue
        ts = _parse_mail_timestamp(msg.get('created_at') or msg.get('createdAt') or msg.get('at'))
        if ts is not None:
            age = max(0.0, now_ts - ts)
            if oldest_age is None or age > oldest_age:
                oldest_age = age
    oldest_min = int(oldest_age // 60) if oldest_age is not None else None
    stalled = bool(oldest_age is not None and oldest_age >= stalled_minutes * 60)
    return {
        'stalled': stalled,
        'unread_mail_count': len(msgs),
        'oldest_unread_minutes': oldest_min,
    }


def _mail_fields(mail, who: str, check: str) -> dict:
    """What a seat's row says about the unread mail of its Run: late mail, or a read that failed."""
    if not isinstance(mail, dict):
        return {}
    if mail.get('unreadable'):
        return {'unread_mail': 'unreadable'}
    if not mail.get('stalled'):
        return {}
    count, minutes = mail.get('unread_mail_count') or 0, mail.get('oldest_unread_minutes')
    return dict(stalled=True, unread_mail_count=count, oldest_unread_minutes=minutes, reason='unread_mail_stalled',
                next_step=f'{who} has {count} unread mail(s) ({minutes}m old); {check}.')


def _format_conflict_record(rec: dict) -> str:
    kind = rec.get('kind')
    if kind == 'worktree':
        wid = rec.get('workspace_id') or 'unknown'
        inst = rec.get('workspace_instance_id')
        return f'{wid} ({inst})' if inst else wid
    seat = rec.get('seat') or kind or 'unknown'
    meta = []
    if rec.get('run'):
        meta.append(rec['run'])
    if rec.get('worktree'):
        meta.append(rec['worktree'])
    return f"{seat} ({', '.join(meta)})" if meta else seat


def _coordinator_rows(obj: ce_pod_reads.Row, terminals, native_terms, inv_problem: str | None,
                      worktrees, wt_problem: str | None, run_reader, worker_lookup, *,
                      ambiguous_wt: bool, ambiguous_run: bool, mail_reader=None, card_workers=None,
                      wt_conflicts: list[dict] | None = None,
                      run_conflicts: list[dict] | None = None) -> list[dict]:
    seat_id = f'coordinator:{obj.repository}:{obj.objective}'
    label = f'coordinator {obj.repository} {obj.objective}'
    project = obj.repository.split('/', 1)[1] if '/' in obj.repository else obj.repository
    wt = _norm_path(obj.worktree)
    common = dict(project=project, worktree=wt, objective=obj.objective, run=obj.run)

    def seat(status, **kwargs):
        return _seat('coordinator', seat_id, label, status, **dict(common, **kwargs))

    if obj.problem is not None:
        return [seat('UNKNOWN', reason='pod_objective_unreadable', detail=obj.problem)]
    if terminals is None:
        return [seat('UNKNOWN', reason=inv_problem or 'terminal_inventory_unavailable')]
    if worktrees is None:
        return [seat('UNKNOWN', reason=wt_problem or 'worktree_inventory_unavailable')]

    all_agent_tabs = [t for t in terminals if t['connected'] and t['agent'] and _same_path(t['worktree'], wt)]
    all_agent_handles = [t['handle'] for t in all_agent_tabs]
    if ambiguous_wt or not obj.run or ambiguous_run:
        reason = 'ambiguous_worktree_join' if ambiguous_wt else ('missing_run' if not obj.run else 'ambiguous_run_join')
        conflicts: list[dict] = []
        detail_parts: list[str] = []
        if ambiguous_wt and wt_conflicts:
            conflicts.extend(wt_conflicts)
            detail_parts.append(
                f"worktree {wt} shared by {', '.join(_format_conflict_record(r) for r in wt_conflicts)}"
            )
        if ambiguous_run and run_conflicts:
            seen_keys = {(r.get('kind'), r.get('seat'), r.get('run'), r.get('worktree')) for r in conflicts}
            for rec in run_conflicts:
                key = (rec.get('kind'), rec.get('seat'), rec.get('run'), rec.get('worktree'))
                if key not in seen_keys:
                    seen_keys.add(key)
                    conflicts.append(rec)
            detail_parts.append(
                f"run {obj.run} shared by {', '.join(_format_conflict_record(r) for r in run_conflicts)}"
            )
        detail = '; '.join(detail_parts) if detail_parts else None
        return [seat('UNKNOWN', reason=reason, detail=detail, conflicts=conflicts, handles=all_agent_handles,
                     next_step='Objective worktree or Run association is unproved; inspect in Orca and Pod.')]

    run_info = run_reader(obj.run)
    common.update(run_state=run_info['state'], run_holder=run_info['coordinator_handle'],
                  run_generation=run_info['generation'])
    if run_info['state'] in ('unreadable', 'mixed_runtime'):
        return [seat('UNKNOWN', reason=run_info['code'] or 'run_unreadable', handles=all_agent_handles)]
    if run_info['state'] == 'ended':
        return [seat('CLOSED', reason=run_info['code'] or 'run_ended',
                     detail='Retained tab present after Run ended (inspect only).' if all_agent_handles else None,
                     handles=all_agent_handles)]

    matched_wts = [w for w in worktrees if w['host_id'] == 'local' and not w['is_archived'] and _same_path(w['path'], wt)]
    if not matched_wts:
        next_step = (
            f'Worktree {wt} is gone, but objective {obj.objective} is still open in Pod '
            f'(kept; issue state not read offline — check that the issue and work are finished first, '
            f'keep if still open). If finished, lead runs: pod resume -o {obj.objective} then '
            f'pod drop -o {obj.objective} --why "finished"'
        )
        return [seat('UNKNOWN', reason='coordinator_workspace_missing',
                     next_step=next_step, handles=all_agent_handles)]
    if len(matched_wts) > 1:
        ws_conflicts = [
            {
                'kind': 'worktree',
                'workspace_id': w['id'],
                'workspace_instance_id': w['instance_id'],
                'worktree': _norm_path(w['path']),
                'branch': w.get('branch'),
            }
            for w in sorted(matched_wts, key=lambda item: (str(item.get('id') or ''), str(item.get('instance_id') or '')))
        ]
        ws_detail = (
            f"worktree {wt} matched multiple local Orca workspaces: "
            + ', '.join(_format_conflict_record(r) for r in ws_conflicts)
        )
        return [seat('UNKNOWN', reason='coordinator_workspace_ambiguous',
                     detail=ws_detail, conflicts=ws_conflicts, handles=all_agent_handles)]
    ws = matched_wts[0]
    common.update(workspace_id=ws['id'], workspace_instance_id=ws['instance_id'])

    holder, run_pk = run_info['coordinator_handle'], run_info['pane_key']
    all_agent_tabs = [t for t in terminals if t['connected'] and t['agent']
                      and (t['worktree_id'] == ws['id'] or _same_path(t['worktree'], wt))]
    all_agent_handles = [t['handle'] for t in all_agent_tabs]
    coord_tabs, possible_workers = [], set()
    if all_agent_tabs:
        workers_info, worker_problem = worker_lookup()
        if worker_problem is not None or workers_info is None:
            return [seat('UNKNOWN', reason=worker_problem or 'worker_list_unavailable', handles=all_agent_handles,
                         next_step='Worker inventory could not be verified; inspect handles in Orca.')]
        if ws['id'] in workers_info['unverified_worktrees']:
            return [seat('UNKNOWN', reason='worker_scope_unverified', handles=all_agent_handles)]
        for tab in all_agent_tabs:
            handle = tab['handle']
            worker_bindings = workers_info['by_handle'].get(handle, ())
            if worker_bindings:
                possible_workers.add(handle)
                exact = (tab['worktree_id'] == ws['id'] and tab['worktree'] == ws['path'] and all(
                    wid == ws['id'] and inc is not None and inc == _terminal_endpoint_incarnation(tab)
                    for wid, inc in worker_bindings))
                if exact:
                    if handle == holder:
                        return [seat('UNKNOWN', reason='run_holder_is_worker', handles=all_agent_handles)]
                    if card_workers is not None:
                        card_workers[handle] = seat_id
                    continue
            coord_tabs.append(tab)

    handles = [t['handle'] for t in coord_tabs]
    placement = _coordinator_placement(obj, project, ws, worktrees)
    panes = {}
    for tab in terminals:
        if tab['connected'] and tab['tab'] and tab['leaf']:
            key = f"{tab['tab']}:{tab['leaf']}"
            panes[key] = panes.get(key, 0) + 1
    proofs, problems = {}, {}
    for tab in coord_tabs:
        handle = tab['handle']
        pk, pk_ok = _terminal_pane_key(tab)
        if not pk_ok:
            problems[handle] = 'terminal_pane_mismatch'
        elif handle == holder and run_pk is not None and pk != run_pk:
            problems[handle] = 'run_pane_key_mismatch'
        elif pk is None or panes[pk] != 1:
            problems[handle] = 'terminal_pane_missing' if pk is None else 'terminal_pane_ambiguous'
        elif handle in possible_workers:
            problems[handle] = 'worker_identity_unproved'
        elif placement is None:
            problems[handle] = 'coordinator_workspace_unproved'
        else:
            identity, problem = _coordinator_identity(tab, native_terms[handle], ws, placement, pk)
            if identity is not None:
                proofs[handle] = identity
            else:
                problems[handle] = problem

    def unknown(reason, unresolved, *, owner=None, detail=None):
        return seat('UNKNOWN', reason=reason, handles=unresolved, owner=owner, detail=detail,
                    next_step='Inspect the coordinator binding in Orca and Pod.')

    owner = proofs.pop(holder, None)
    if owner and all_agent_tabs and any(row['worktree_id'] == ws['id'] for row in workers_info['old']):
        # A worker of an earlier Orca start may be live here in a tab that no worker row names any more.
        problems = {handle: why for handle, why in problems.items() if why != 'live_coordinator_launch_unproved'}
    if owner is None:
        reason = problems.get(holder)
        if reason in (None, 'live_coordinator_launch_unproved', 'coordinator_workspace_unproved'):
            detail = reason or ('run_holder_unbound' if holder is None else 'run_holder_not_in_workspace')
            reason = 'coordinator_association_unproved'
        else:
            detail = None
        return [unknown(reason, handles, detail=detail)]

    if problems:
        reasons = sorted(set(problems.values()))
        reason = 'coordinator_association_unproved'
        if len(reasons) == 1 and reasons[0] != 'live_coordinator_launch_unproved':
            reason = reasons[0]
        rows = [unknown(reason, list(problems), owner=owner, detail=', '.join(reasons) if reason not in reasons else None)]
        for handle, identity in proofs.items():
            rows.append(_seat('coordinator', f'{seat_id}:pane:{handle}', label, 'TWIN',
                              owner=owner, **identity, **common))
        return rows
    mail_info = mail_reader(obj.run, owner['handle']) if callable(mail_reader) else {}
    extra = _mail_fields(mail_info, 'Coordinator', 'check pane; if it is gone, run sudo omctl host orca resume-owed apply')
    if proofs:
        siblings = sorted(proofs)
        dup_extra = dict(extra)
        dup_extra['reason'] = 'duplicate_with_winner'
        dup_extra['next_step'] = 'Inspect duplicate coordinator handles in Orca; do not close the winner or any worker.'
        return [seat(
            'DUPLICATE',
            winner=owner['handle'],
            siblings=siblings,
            handles=[owner['handle'], *siblings],
            **owner,
            **dup_extra,
        )]
    return [seat('BACK', **owner, **extra)]


def _lab_workspace_state(rec: dict, worktrees: list[dict]) -> tuple[str, str | None]:
    ws_id, ws_inst = rec['workspace_id'], rec['workspace_instance_id']
    repo_id, wt_path = rec['analysts_project_id'], _norm_path(rec['terminal']['worktreePath'])
    by_id = [w for w in worktrees if w['id'] == ws_id]
    by_inst = [w for w in worktrees if w['instance_id'] == ws_inst]
    if not by_id and not by_inst:
        return 'gone', None
    if len(by_id) != 1 or len(by_inst) != 1 or by_id[0] is not by_inst[0]:
        return 'mismatch', 'workspace_instance_mismatch'
    row = by_id[0]
    if (row['host_id'] != 'local' or row['is_main'] is not False or row['repo_id'] != repo_id
            or not _same_path(row['path'], wt_path) or row.get('branch') or row.get('head')):
        return 'mismatch', 'workspace_instance_mismatch'
    if row['is_archived']:
        return 'archived', None

    lab_id = f'{repo_id}::{wt_path}'
    labs = [w for w in worktrees if w['id'] == lab_id]
    if len(labs) != 1:
        return 'mismatch', 'lab_parent_invalid'
    lab, lab_raw = labs[0], labs[0]['raw']
    if (lab['host_id'] != 'local' or lab['repo_id'] != repo_id or not _same_path(lab['path'], wt_path)
            or lab['is_main'] is not True or lab['is_archived'] or lab.get('branch') or lab.get('head')
            or not coord._valid_instance_id(lab['instance_id'])
            or any(lab_raw.get(k) is not None for k in ('parentWorktreeId', 'parentWorktreeInstanceId', 'parent'))):
        return 'mismatch', 'lab_parent_invalid'

    raw = row['raw']
    if row.get('parent_worktree_id') != lab_id or raw.get('lineage') is None:
        return 'mismatch', 'lab_lineage_mismatch'
    try:
        lab_info = {'id': lab_id, 'instance_id': lab['instance_id'], 'selector': 'id:' + lab_id}
        coord._verify_lab_parent_metadata(raw, lab_info, root_str=wt_path, expected_repo_id=repo_id)
        expected = (ws_id, ws_inst, lab_id, lab['instance_id'])
        if coord._normalize_native_lineage(raw['lineage']) != expected:
            return 'mismatch', 'lab_lineage_mismatch'
        if raw.get('workspaceLineage') is not None and coord._normalize_native_workspace_lineage(raw['workspaceLineage']) != expected:
            return 'mismatch', 'lab_lineage_mismatch'
    except coord.Refused:
        return 'mismatch', 'lab_lineage_mismatch'
    return 'present', None


def _analyst_terminal_conflict(tab: dict, rec: dict, *, expect_rec_pane: bool) -> str | None:
    ws_id, ws_inst, rec_term = rec['workspace_id'], rec['workspace_instance_id'], rec['terminal']
    if any(not isinstance(tok, str) or tok != ws_inst for tok in tab.get('instance_tokens', ())):
        return 'terminal_workspace_instance_mismatch'
    if (tab['worktree_id'] != ws_id or not _same_path(tab['worktree'], rec_term['worktreePath'])
            or (tab['repo_id'] is not None and tab['repo_id'] != rec['analysts_project_id'])
            or (tab['is_main'] is not None and tab['is_main'] is not False)
            or tab.get('branch') not in (None, '') or tab.get('head') not in (None, '')):
        return 'terminal_workspace_mismatch'
    pk, pk_ok = _terminal_pane_key(tab)
    if not pk_ok:
        return 'terminal_pane_mismatch'
    if expect_rec_pane:
        if tab['incarnation_id'] != rec_term['incarnationId']:
            return 'incarnation_conflict'
        if tab['tab'] != rec_term.get('tabId') or tab['leaf'] != rec_term.get('leafId') or pk is None:
            return 'terminal_pane_mismatch'
    return None


def _classify_analyst(rec: dict, terminals, all_handles: set[str], inv_problem: str | None,
                      worktrees, wt_problem: str | None, run_reader, *, pod_problem: str | None = None) -> dict:
    ws_id, ws_inst, topic = rec['workspace_id'], rec['workspace_instance_id'], rec['topic']
    seat_id, label, rec_term = f'analyst:{ws_inst}', f'analyst {topic}', rec['terminal']
    rec_handle, rec_inc, wt_path = rec_term['handle'], rec_term['incarnationId'], _norm_path(rec_term['worktreePath'])
    common = dict(project=rec['studied_repo'], worktree=wt_path, workspace_id=ws_id, workspace_instance_id=ws_inst,
                  objective=rec['objective'], run=rec['run'],
                  route=rec['route'] if isinstance(rec.get('route'), dict) else None)

    if terminals is None:
        return _seat('analyst', seat_id, label, 'UNKNOWN', reason=inv_problem or 'terminal_inventory_unavailable', **common)
    if worktrees is None:
        return _seat('analyst', seat_id, label, 'UNKNOWN', reason=wt_problem or 'worktree_inventory_unavailable', **common)

    ws_connected = [t for t in terminals if t['connected']
                    and (t['worktree_id'] == ws_id or ws_inst in t.get('instance_tokens', ()))]
    all_ws_handles = [t['handle'] for t in ws_connected]
    rec_connected = [t for t in terminals if t['connected'] and t['handle'] == rec_handle]
    if pod_problem:
        return _seat('analyst', seat_id, label, 'UNKNOWN', reason=pod_problem, handles=all_ws_handles, **common)

    run_info = run_reader(rec['run'])
    run_meta = dict(common, run_state=run_info['state'], run_holder=run_info['coordinator_handle'],
                    run_generation=run_info['generation'])
    if run_info['state'] in ('unreadable', 'mixed_runtime'):
        return _seat('analyst', seat_id, label, 'UNKNOWN', reason=run_info['code'] or 'run_unreadable',
                     handles=all_ws_handles, **run_meta)

    ws_state, ws_reason = _lab_workspace_state(rec, worktrees)
    if ws_state == 'mismatch':
        return _seat('analyst', seat_id, label, 'UNKNOWN', reason=ws_reason or 'workspace_instance_mismatch',
                     handles=all_ws_handles,
                     next_step='Lab workspace identity or lineage does not match record; inspect before acting.', **run_meta)
    for tab in ws_connected:
        conflict = _analyst_terminal_conflict(tab, rec, expect_rec_pane=False)
        if conflict is not None:
            return _seat('analyst', seat_id, label, 'UNKNOWN', reason=conflict, handles=all_ws_handles, **run_meta)
    for tab in rec_connected:
        conflict = _analyst_terminal_conflict(tab, rec, expect_rec_pane=True)
        if conflict is not None:
            return _seat('analyst', seat_id, label, 'UNKNOWN', reason=conflict,
                         handles=all_ws_handles or [tab['handle']], **run_meta)

    # Mandatory Owner rule (a): positively ended Run in same runtime -> CLOSED (even with retained tab).
    if run_info['state'] == 'ended':
        if ws_state in ('gone', 'archived') and ws_connected:
            return _seat('analyst', seat_id, label, 'UNKNOWN', reason='workspace_gone_with_live_tab',
                         handles=all_ws_handles, **run_meta)
        retained_handles = [t['handle'] for t in ws_connected if t['handle'] == rec_handle]
        reason = ('workspace_gone_and_run_ended' if ws_state in ('gone', 'archived')
                  else 'run_ended_with_retained_tab' if retained_handles else 'run_ended')
        return _seat('analyst', seat_id, label, 'CLOSED', reason=reason,
                     detail='Retained tab present after Run ended (inspect only).' if retained_handles else None,
                     handles=retained_handles, **run_meta)
    if ws_state in ('gone', 'archived'):
        if not ws_connected:
            return _seat('analyst', seat_id, label, 'CLOSED',
                         reason='workspace_gone' if ws_state == 'gone' else 'workspace_archived', **run_meta)
        return _seat('analyst', seat_id, label, 'UNKNOWN', reason='workspace_gone_with_live_tab',
                     handles=all_ws_handles, **run_meta)
    if run_info['generation'] != rec['run_generation']:
        return _seat('analyst', seat_id, label, 'UNKNOWN', reason='run_generation_mismatch',
                     handles=all_ws_handles, **run_meta)

    holder, run_pk, rec_pk = run_info['coordinator_handle'], run_info['pane_key'], f"{rec_term['tabId']}:{rec_term['leafId']}"
    if (holder == rec_handle and run_pk is not None and run_pk != rec_pk) or any(
            holder and tab['handle'] == holder and run_pk is not None and _terminal_pane_key(tab)[0] != run_pk
            for tab in ws_connected):
        return _seat('analyst', seat_id, label, 'UNKNOWN', reason='run_pane_key_mismatch',
                     handles=all_ws_handles, **run_meta)

    ws_agent_tabs = [t for t in ws_connected if t['agent']]
    if holder is not None and holder != rec_handle and ws_agent_tabs:
        return _seat('analyst', seat_id, label, 'UNKNOWN', reason='run_holder_mismatch',
                     handles=[t['handle'] for t in ws_agent_tabs],
                     next_step='Run holder conflicts with recorded seat identity; inspect in Orca.', **run_meta)

    # A Lab workspace also hosts helpers. Only the validated receipt identifies this Analyst.
    analyst_tabs = [t for t in ws_agent_tabs if t['handle'] == rec_handle]
    winner = next((t for t in analyst_tabs if not t['orphaned'] and holder == rec_handle), None)
    live_res = _classify_live_tabs('analyst', seat_id, label, analyst_tabs, winner, run_meta,
                                   rec_handle=rec_handle, rec_inc=rec_inc)
    if live_res is not None:
        return live_res
    if ws_connected:
        return _seat('analyst', seat_id, label, 'HELD', handles=all_ws_handles,
                     reason='reopened_or_unverified_tab' if ws_agent_tabs else 'non_agent_tab_present',
                     next_step='Other tabs remain open in the Lab workspace; inspect before bringing Analyst back.',
                     **run_meta)
    if holder is not None:
        if holder != rec_handle:
            return _seat('analyst', seat_id, label, 'UNKNOWN', reason='run_holder_mismatch',
                         handles=[holder] if holder in all_handles else [],
                         next_step='Analyst Run holder differs from recorded terminal; inspect before recovery.', **run_meta)
        if holder in all_handles:
            return _seat('analyst', seat_id, label, 'HELD', reason='run_holder_live', handles=[holder],
                         next_step='Analyst Run holder is still live in Orca; inspect before recovery.', **run_meta)

    # Mandatory Owner rule (b): exact present Lab workspace + exact Lab lineage + live Run + no tab -> OWED.
    return _seat('analyst', seat_id, label, 'OWED',
                 next_step=(f'Director attention required for Analyst {topic} in Lab workspace {ws_inst} '
                            '(retained .analyst receipt blocks fresh-pane launch preflight).'), **run_meta)


def _check_analyst_launch(seat, record, launches, adapter, runtime, terminals):
    """Codex has a footer and argv instead of Claude's inline settings. Both need an exclusive provider."""
    if (record.get('route') or {}).get('agent') != 'codex' or seat['status'] != 'BACK':
        return _check_claude_launch(seat, record, launches)
    pane = terminals.get(seat['handle'])
    try:
        process, _, fenced = coord._analyst_provider(adapter, runtime, record, pane, proc=coord.PROC)
        if fenced and process == record.get('process') and not coord.stopped_analyst_twins(record, pane):
            return dict(seat, launch_settings='verified')
    except (OSError, ValueError, KeyError, coord.Refused, roles.RoleProblem):
        return dict(seat, status='UNKNOWN', launch_settings='unknown', reason='codex_launch_unverified')
    return dict(seat, status='DRIFTED', launch_settings='drifted', reason='codex_launch_settings_drifted',
                detail='The retained Codex launch or its exclusive process does not match the Analyst receipt.')


def _one_row_per_coordinator(rows, other_runs, run_reader, worktrees):
    """(rows, {(repository, job): its other jobs}): one Run is one coordinator, judged in the folder where it lives (#1304).

    Only the launch record of the exact tab that the Run names joins its jobs. Without it each job keeps its own row."""
    by_run: dict[str, list[ce_pod_reads.Row]] = {}
    kept, same_seat = [], {}
    for row in sorted(rows, key=lambda r: (r.repository, r.objective)):
        if row.problem is None and row.run and row.run not in other_runs:
            by_run.setdefault(row.run, []).append(row)
        else:
            kept.append(row)
    for run_id, jobs in by_run.items():
        homes = {}
        if len({row.repository for row in jobs}) == 1:
            with contextlib.suppress(OSError, ValueError):
                homes = coord.recorded_coordinator_homes(
                    jobs[0].repository.rpartition('/')[2], run_id, run_reader(run_id)['coordinator_handle'])
        if len(homes) != 1:
            kept.extend(jobs)
            continue
        (home, started_for), = homes.items()
        matched_home = [w for w in worktrees or () if w['host_id'] == 'local' and not w.get('is_archived') and _same_path(w['path'], home)]
        live_branch = matched_home[0]['branch'] if len(matched_home) == 1 else None
        first = coord.coordinator_first_job(jobs, home, started_for, branch=live_branch)
        if others := [row.objective for row in jobs if row is not first]:
            same_seat[first.repository, first.objective] = others
        if not _same_path(first.worktree, home):    # The launch record proves the folder; its branch is no job's.
            branch = live_branch or next((w['branch'] for w in worktrees or () if w['host_id'] == 'local' and _same_path(w['path'], home)), None)
            first = dataclasses.replace(first, worktree=home, branch=branch)
        kept.append(first)
    return kept, same_seat


def _check_coordinator_launch(seat, obj, launches):
    """A Claude coordinator that runs without its launch settings is DRIFTED, also in a tab that Orca reopened.

    Its own receipt names the conversation and route. Without that, or without the live command line, the seat keeps
    its status and `launch_settings` says unknown."""
    reopened = seat['status'] == 'UNKNOWN' and seat.get('reason') == 'coordinator_association_unproved'
    handle = seat.get('handle') if seat['status'] == 'BACK' else (seat['handles'] or [None])[0]
    if handle is None or not (seat['status'] == 'BACK' or reopened and len(seat['handles']) == 1):
        return seat
    try:
        receipt = coord._find_coordinator_receipt(pathlib.Path(seat['worktree']), objective_id=obj.objective, run_id=obj.run,
                                                  live_handle=None if reopened else handle,
                                                  run_holder=None if reopened else handle)     # BACK: the Run names it.
        session, route = receipt.get('provider_session'), receipt['route']
        if route['agent'] != 'claude':
            return seat
        projection = coord.direct_claude_status(pathlib.Path(seat['worktree']), session)[1] if session else {}
    except (coord.Refused, roles.RoleProblem, OSError, ValueError, KeyError, TypeError):
        return seat
    launch = launches().get(handle) if session else None
    if launch is None or launch.get('session') != session:
        return seat if reopened else dict(seat, route=route, launch_settings='unknown')
    checked = _check_claude_launch(dict(seat, status='BACK', handle=handle, route=route),
                                   dict(projection, provider_session=session), launches)
    if checked['status'] == 'DRIFTED' or not reopened:
        return checked
    return seat


def _check_claude_launch(seat, record, launches):
    role, route = seat['kind'], seat.get('route') or {}
    if route.get('agent') != 'claude' or seat['status'] not in ('BACK', 'HELD'):
        return seat
    analyst = role == 'analyst'
    session = coord._analyst_record_session(record) if analyst else record.get('provider_session')
    handle = seat.get('handle')
    if seat['status'] == 'HELD':
        if seat.get('reason') != 'reopened_or_unverified_tab':
            return seat
        handles = seat['handles']
        candidate = launches().get(handles[0]) if len(handles) == 1 else None
        if not session or not candidate or candidate.get('session') != session:
            return dict(seat, launch_settings='unknown')
        handle = handles[0]
    launch = launches().get(handle)
    options = (restart.claude_launch_options(launch['argv']) if launch and session
               and launch.get('session') == session else None)
    if options is None:
        return dict(seat, status='UNKNOWN', launch_settings='unknown', reason='claude_launch_unverified')
    settings = restart.claude_inline_settings(options)
    problems = []
    if '--settings' not in options:
        problems.append('missing --settings')
    projection = record.get('projection') if analyst else record
    settings_unverified = settings is None
    if settings is not None:
        if 'statusLine' not in settings:
            problems.append('missing statusline')
        elif isinstance(projection, dict) and projection.get('status_nonce'):
            try:
                status = roles.statusline_settings(dict(projection, project=seat['project']),
                                                   topic=record['topic'] if analyst else None)
            except (KeyError, ValueError):
                settings_unverified = True
            else:
                if not roles.statusline_matches(settings['statusLine'], status['statusLine']):
                    problems.append('statusline differs from role settings')
        else:
            settings_unverified = True
    flags = roles.role_mcp_flags(role, 'claude')
    extra_blocked = 0
    valid_extra_mcp = lambda rule: isinstance(rule, str) and bool(re.fullmatch(r'mcp__[A-Za-z0-9._:/-]+', rule))
    if flags:
        fenced = flags[0] in options and all(options.get(flag) == value
                                             for flag, value in zip(flags[1::2], flags[2::2]))
    elif settings is not None:
        permissions = settings.get('permissions')
        deny = permissions.get('deny') if isinstance(permissions, dict) else None
        required = ['mcp__' + server for server in roles.ROLE_DENIED_MCP_SERVERS
                    if server not in roles.ROLE_BROWSER_POLICY[role]['servers']]
        fenced = isinstance(deny, list) and all(rule in deny for rule in required)
    else:
        fenced = None
    if fenced is False or launch['scope'] != [roles.role_browser_env(role)['CE_BROWSER_SCOPE']]:
        problems.append('role MCP fences differ')
    if analyst:
        if settings is not None and not settings_unverified and not problems:
            expected = coord.claude_seat_settings(role, route, seat['project'], projection, topic=record['topic'])
            expected_perms = expected.get('permissions') if isinstance(expected.get('permissions'), dict) else None
            actual_perms = settings.get('permissions') if isinstance(settings.get('permissions'), dict) else None
            expected_deny = expected_perms.get('deny') if expected_perms else None
            actual_deny = actual_perms.get('deny') if actual_perms else None
            compare_expected = dict(expected, statusLine=settings['statusLine'])
            if (isinstance(expected_deny, list) and isinstance(actual_deny, list)
                    and all(isinstance(r, str) for r in actual_deny)
                    and len(actual_deny) == len(set(actual_deny))
                    and all(r in actual_deny for r in expected_deny)
                    and all(valid_extra_mcp(r) for r in actual_deny if r not in expected_deny)):
                compare_expected['permissions'] = dict(expected_perms, deny=actual_deny)
                extra_blocked = len(set(actual_deny) - set(expected_deny))
            # The callback already matched above, including the previous supported refresh interval.
            if settings != compare_expected:
                problems.append('Analyst launch settings differ')
        pane = launch.get('terminal') or record.get('terminal')
        if pane:
            if launch.get('process') and launch['process'] != record.get('process'):
                problems.append('Analyst process differs')
            try:
                if coord.stopped_analyst_twins(record, pane):
                    problems.append('stopped Analyst twin')
            except (OSError, ValueError, coord.Refused, roles.RoleProblem):
                problems.append('stopped Analyst twin not ruled out')
    seat = dict(seat)
    if settings_unverified:
        seat.update(launch_settings='unknown', reason='claude_settings_unverified')
    else:
        seat['launch_settings'] = 'drifted' if problems else 'verified'
    if problems:
        seat.update(status='DRIFTED', reason='claude_launch_settings_drifted', detail=', '.join(problems),
                    command=None, next_step='Report to the authorized operator for guarded recovery.')
    elif not settings_unverified and extra_blocked > 0:
        note = f'blocks {extra_blocked} more than required'
        seat['detail'] = '; '.join(filter(None, (seat.get('detail'), note)))
    return seat


def _unproved_seat(seat, record, gap):
    """A live, fenced role that Orca does not associate with its pane and retained Run is HELD, or UNKNOWN if unread."""
    return dict(seat, status='UNKNOWN' if gap in roles.ROLE_UNREAD else 'HELD', reason=gap,
                detail=roles.ROLE_GAPS[gap],
                next_step='Read the report again.' if gap in roles.ROLE_UNREAD else
                f"The provider is live. Compare its terminal with retained Run {record['run']} before any recovery.")


def _proved_standing_seat(record, native_terms, run_reader, current_reader, *, term_problem=None):
    """BACK needs the live launch, the Director's full catalog, and Orca's agreement on the pane and retained Run."""
    try:
        observed = roles.standing_role_process(record)
    except roles.RoleProblem as error:
        role, project = record['role'], record['project']
        next_step = {
            'rebind_launch_unverified': error.message,
            'rebind_session_mismatch': 'Inspect the provider in the role worktree and identify its session.',
            'role_process_duplicate': 'Inspect the two live providers before recovering the retained session.',
        }.get(error.code)
        detail = error.message
        if role == 'lead' and record['state'] == 'parked' and error.code == 'rebind_launch_unverified':
            detail = 'The provider launch could not be verified.'
            next_step = 'Inspect the unfenced provider tab in Orca.'
        return _seat(role, 'director' if role == 'director' else f'lead:{project}', roles.label(role, project),
                     'DUPLICATE' if error.code == 'role_process_duplicate' else 'UNKNOWN',
                     project=project, worktree=record['worktree'], run=record['run'],
                     route=roles.admitted_route(record), reason=error.code, detail=detail, next_step=next_step)
    if observed is None:
        return None
    role, project = record['role'], record['project']
    handle = observed.get('handle') or record.get('terminal')
    pane = native_terms.get(handle) or {}
    run = run_reader(record['run'])
    warnings = roles.role_layout_warnings(record, dict(observed, handle=handle), pane, run['coordinator_handle'],
                                         inspect_only=record['state'] == 'parked' or run['state'] != 'live',
                                         generation=run['generation'], run_pane_key=run['pane_key'])
    seat = _seat(role, 'director' if role == 'director' else f'lead:{project}', roles.label(role, project), 'BACK',
                 project=project, worktree=record['worktree'], run=record['run'], record_state=record['state'],
                 route=roles.admitted_route(record), handle=handle, handles=[handle] if handle else [],
                 pane_key=observed.get('pane_key'), incarnation=pane.get('incarnationId'), run_state=run['state'],
                 run_holder=run['coordinator_handle'], run_generation=run['generation'])
    seat['warnings'] = warnings
    launch = dict(observed, session=record['provider_session'])
    seat = _check_claude_launch(seat, record, lambda: {handle: launch})
    if seat['status'] != 'BACK':
        return seat
    if role == 'director' and seat.get('launch_settings') != 'unknown':
        missing = roles.director_catalog_gaps(record, observed['argv'])
        if missing:
            return dict(seat, status='HELD', launch_settings='drifted', reason='director_catalog_unverified',
                        detail='missing ' + ', '.join(missing), command=None,
                        next_step='Report to the authorized operator for guarded recovery.')
    if term_problem is not None:
        return dict(_unproved_seat(seat, record, 'terminal_unreadable'), detail=str(term_problem))
    if run['state'] == 'ended':
        return dict(seat, status='HELD', reason=run['code'] or 'run_ended',
                    next_step=f"Retained Run {record['run']} has ended. Inspect it before any recovery.")
    if run['state'] != 'live':
        return dict(_unproved_seat(seat, record, 'run_unreadable'), reason=run['code'] or 'run_unreadable')
    gap = roles.role_association_gap(
        record, observed, pane, roles.RunView(run['coordinator_handle'], run['generation'], run['pane_key']),
        lambda: current_reader(handle, record['run']))
    return _unproved_seat(seat, record, gap) if gap else seat


def build_report(*, store=None, native=None, analyst_status_root=None, for_card=False) -> dict:
    """Build the strictly read-only seat recovery projection (stable JSON contract for #684)."""
    role_scan = roles.RoleRecords(store or st.Store()).inspect_rows(include_unstarted=False)
    guard = _NativeGuard(native or pod_fam.Native('os'))
    terminals, term_rt, term_problem = pod_fam.terminal_inventory_snapshot(guard)
    all_handles = {t['handle'] for t in terminals} if terminals is not None else set()
    native_terms = ({} if terminals is None else
                    {row['handle']: row for row in guard.terminal_frame['result']['terminals']})
    launches = None

    def launch_census():
        nonlocal launches
        if launches is None:
            launches = restart.live_claude_launches(native_terms.values(), orca=guard.orca, runtime=term_rt)
        return launches

    worktrees, wt_rt, wt_problem = pod_fam.worktree_inventory_snapshot(guard)
    if worktrees is not None and term_rt is not None and wt_rt != term_rt:
        worktrees, wt_problem = None, 'mixed_runtime'

    try:
        pod_rows = guard.pod_objectives()
        pod_source = {'ok': True, 'code': None, 'detail': None}
    except ce_pod_reads.Problem as exc:
        pod_rows, pod_source = None, {'ok': False, 'code': exc.code, 'detail': str(exc)}
    except Exception as exc:
        pod_rows, pod_source = None, {'ok': False, 'code': 'pod_unavailable', 'detail': str(exc)}

    analyst_scan = coord.scan_folder_analyst_records(status_root=analyst_status_root)
    run_cache: dict[str, dict] = {}
    run_reader = lambda run_id: _read_run(guard, run_id, term_rt, run_cache)
    current_reader = lambda handle, run_id: _read_current_run(guard, handle, run_id, term_rt)
    workers_state: dict = {'loaded': False, 'value': None, 'problem': None}

    def worker_lookup():
        if not workers_state['loaded']:
            workers_state['loaded'] = True
            if term_rt is None:
                workers_state['problem'] = term_problem or 'terminal_runtime_missing'
            else:
                workers_state['value'], workers_state['problem'] = _active_workers_by_handle(guard, term_rt)
        return workers_state['value'], workers_state['problem']

    seats: list[dict] = []
    for err in role_scan['errors']:
        if err['code'] == 'roles_unreadable':
            continue
        r_kind, r_proj = err.get('role') or 'lead', err.get('project')
        s_id = 'director' if r_kind == 'director' else f"lead:{r_proj or err['file']}"
        s_label = f"role {err['file']}"
        if r_proj:
            try:
                s_label = roles.label(r_kind, r_proj)
            except roles.RecordError:
                pass
        seats.append(_seat(r_kind, s_id, s_label, 'UNKNOWN', reason=err['code'], detail=err['detail'], project=r_proj))

    role_runs_by_id: dict[str, list[dict]] = {}
    for r in role_scan['rows']:
        r_run = r.get('run')
        if isinstance(r_run, str) and roles.RUN.fullmatch(r_run):
            r_kind = r['role']
            r_proj = r.get('project') or 'os'
            r_seat = 'director' if r_kind == 'director' else f'lead:{r_proj}'
            role_runs_by_id.setdefault(r_run, []).append({
                'kind': r_kind,
                'seat': r_seat,
                'project': r_proj,
                'worktree': _norm_path(r.get('worktree')),
                'run': r_run,
            })
    role_runs = set(role_runs_by_id)
    registered_projects = None
    if any(row['role'] == 'lead' for row in role_scan['rows']):
        try:
            projects = c.config()['repos']
        except (OSError, ValueError, KeyError, TypeError):
            pass
        else:
            if isinstance(projects, list):
                registered_projects = projects
    for row in sorted(role_scan['rows'], key=lambda r: (0 if r['role'] == 'director' else 1, str(r.get('project') or ''))):
        parked = (_parked_run_observation(row, run_reader, term_problem)
                  if row['role'] == 'lead' and row.get('state') == 'parked' else None)
        process_proof = roles.settled_standing_role(row) and (
            row['role'] == 'director' or row['project'] in (registered_projects or ()))
        seat = (_proved_standing_seat(row, native_terms, run_reader, current_reader, term_problem=term_problem)
                if process_proof else None)
        if seat is None:
            seat = _classify_role(row, terminals, all_handles, term_problem, run_reader, registered_projects)
            seat = _check_claude_launch(seat, row, launch_census)
            if seat['status'] == 'BACK':
                if seat.get('launch_settings') == 'unknown':
                    seat.update(status='UNKNOWN')
                else:
                    seat.update(status='HELD', reason='rebind_process_unverified',
                                next_step='Inspect the provider. The role has no verified live OS process.')
        if parked:
            info, detail = parked
            # Registry and terminal failures can return before _classify_role inspects an interrupted operation.
            if row.get('pending') or row.get('retire_close'):
                seat['next_step'] = _interrupted_role_hint(row)
            seat.update(record_state='parked', run=row.get('run'), run_state=info['state'], run_holder=info['coordinator_handle'],
                        run_generation=info['generation'], command=None,
                        detail=' '.join(filter(None, (seat.get('detail'), detail))))
            # Include retained panes for inspection. Only connected agents count as duplicates.
            listed = [t['handle'] for t in terminals or ()
                      if t['handle'] == row.get('terminal') or _same_path(t['worktree'], row['worktree'])]
            if listed:
                seat['handles'] = list(dict.fromkeys(seat['handles'] + listed))
                if seat['reason'] not in ('unexpected_tab_in_parked_role', 'unexpected_tabs_in_parked_role',
                                          'rebind_launch_unverified'):
                    seat['next_step'] = ' '.join(filter(None, (seat.get('next_step'), 'Inspect the tab in Orca.')))
            if info['state'] in ('unreadable', 'mixed_runtime'):
                seat['status'] = 'UNKNOWN'
                if seat['reason'] in (None, 'role_parked', 'unexpected_tab_in_parked_role', 'unexpected_tabs_in_parked_role'):
                    seat['reason'] = info['code'] or 'run_unreadable'
            if for_card and seat['next_step']:
                seat['detail'] += ' ' + seat['next_step']
        if for_card:
            seat['recorded_handle'] = row.get('terminal')
        seats.append(seat)

    for err in analyst_scan['errors']:
        if err['code'] == 'analyst_records_unreadable':
            continue
        tag = f"{err['workspace_dir']}/{err['file']}" if err.get('file') else str(err['workspace_dir'])
        seats.append(_seat('analyst', f'analyst:{tag}', f'analyst {tag}', 'UNKNOWN', reason=err['code'], detail=err['detail']))

    by_ws_inst: dict[str, list[dict]] = {}
    by_analyst_obj: dict[tuple[str, str], list[dict]] = {}
    analyst_runs_by_id: dict[str, list[dict]] = {}
    analyst_runs, known_analyst_ws_ids = set(), set()
    for rec in analyst_scan['records']:
        ws_inst = rec['workspace_instance_id']
        by_ws_inst.setdefault(ws_inst, []).append(rec)
        known_analyst_ws_ids.add(rec['workspace_id'])
        analyst_runs.add(rec['run'])
        analyst_runs_by_id.setdefault(rec['run'], []).append({
            'kind': 'analyst',
            'seat': f'analyst:{ws_inst}',
            'objective': rec['objective'],
            'worktree': _norm_path(rec['terminal']['worktreePath']),
            'run': rec['run'],
        })
        by_analyst_obj.setdefault((f"folder-{rec['analysts_project_id']}", rec['objective']), []).append(rec)

    import ce_hermes_broker as hb
    pod_home = getattr(getattr(guard.native, 'hb', None), 'HOME', hb.HOME)
    coord_rows, analyst_pod_problems = [], {}
    for obj in (pod_rows or ()):
        if ce_pod_reads.FOLDER_NAMESPACE.fullmatch(obj.repository):
            if obj.problem is not None:
                seats.append(_seat('analyst', f'analyst:{obj.objective}', f'analyst {obj.objective}', 'UNKNOWN',
                                   reason='pod_objective_unreadable', detail=obj.problem, objective=obj.objective))
                continue
            if obj.run:
                analyst_runs.add(obj.run)
                if not any(item.get('objective') == obj.objective for item in analyst_runs_by_id.get(obj.run, ())):
                    analyst_runs_by_id.setdefault(obj.run, []).append({
                        'kind': 'analyst',
                        'seat': f'analyst:objective:{obj.repository}:{obj.objective}',
                        'objective': obj.objective,
                        'worktree': _norm_path(obj.worktree),
                        'run': obj.run,
                    })
            matched_records = by_analyst_obj.get((obj.repository, obj.objective), ())
            # Both Pod identifiers exclude colons, so the full pair is unambiguous.
            seat_id = f'analyst:objective:{obj.repository}:{obj.objective}'
            if not matched_records:
                seats.append(_seat('analyst', seat_id, f'analyst {obj.objective}', 'UNKNOWN',
                                   reason='unmatched_lab_objective', worktree=_norm_path(obj.worktree),
                                   objective=obj.objective, run=obj.run,
                                   next_step='Open Lab Pod objective has no matching .analyst receipt; inspect in Pod and Orca.'))
            elif guard.halted:
                for rec in matched_records:
                    analyst_pod_problems[id(rec)] = 'read_cleanup_unknown'
            else:
                try:
                    pod_env = pod_fam.pod_state_env(os.environ, home=pod_home)
                    binding = ce_pod_reads.read_folder_objective_binding(
                        obj.repository, obj.objective,
                        expected_worktree=obj.worktree if isinstance(obj.worktree, str) else '',
                        expected_run=obj.run, env=pod_env, home=pod_home,
                    )
                except ce_pod_reads.Problem:
                    for rec in matched_records:
                        analyst_pod_problems[id(rec)] = 'analyst_pod_objective_mismatch'
                else:
                    matched_exact = False
                    for rec in matched_records:
                        rec_sel = rec.get('workspace_selector') or ('id:' + rec['workspace_id'])
                        if (f"folder-{rec['analysts_project_id']}" == obj.repository
                                and rec['run'] == obj.run
                                and _same_path(rec['terminal']['worktreePath'], obj.worktree)
                                and binding['workspace_id'] == rec_sel
                                and binding['workspace_instance_id'] == rec['workspace_instance_id']):
                            matched_exact = True
                        else:
                            analyst_pod_problems[id(rec)] = 'analyst_pod_objective_mismatch'
                    if not matched_exact:
                        seats.append(_seat(
                            'analyst', seat_id, f'analyst {obj.objective}', 'UNKNOWN',
                            reason='unmatched_lab_objective', worktree=_norm_path(obj.worktree),
                            workspace_id=binding['workspace_id'].removeprefix('id:'),
                            workspace_instance_id=binding['workspace_instance_id'],
                            objective=obj.objective, run=obj.run,
                            next_step='Open Lab Pod objective has no matching .analyst receipt; inspect in Pod and Orca.',
                        ))
            continue
        coord_rows.append(obj)

    for obj in list(coord_rows):  # A job that a standing role runs in its own folder is no second seat (#1304).
        owners = role_runs_by_id.get(obj.run, ()) if obj.problem is None and obj.run else ()
        if len(owners) == 1 and _same_path(obj.worktree, owners[0]['worktree']):
            coord_rows.remove(obj)
            next(s for s in seats if s['seat'] == owners[0]['seat']).setdefault('jobs', []).append(obj.objective)

    coord_rows, same_seat = _one_row_per_coordinator(
        coord_rows, role_runs_by_id.keys() | analyst_runs_by_id.keys(), run_reader, worktrees)
    # Only a verified vacant Run can yield its folder to another coordinator.
    # The wait text describes the job, never the identity of the holder.
    waiting_runs = set()
    for obj in coord_rows:
        if (not for_card and obj.run and obj.pr and not obj.problem and not obj.unaccepted and obj.waits
                and terminals is not None and worktrees is not None and term_rt
                and obj.run not in role_runs_by_id and obj.run not in analyst_runs_by_id
                and sum(r.run == obj.run for r in coord_rows) == 1
                and (obj.repository, obj.objective) not in same_seat):
            info = run_reader(obj.run)
            if info['state'] == 'live' and info['coordinator_handle'] is None:
                waiting_runs.add(obj.run)
    wt_objectives: dict[str, list[ce_pod_reads.Row]] = {}
    run_objectives: dict[str, list[ce_pod_reads.Row]] = {}
    for obj in sorted(coord_rows, key=lambda o: (o.repository, o.objective)):
        if obj.problem is None:
            wt_key = _norm_path(obj.worktree)
            if wt_key and obj.run and obj.run not in waiting_runs:
                wt_objectives.setdefault(wt_key, []).append(obj)
            if obj.run:
                run_objectives.setdefault(obj.run, []).append(obj)

    def _coord_conflict_rec(row: ce_pod_reads.Row) -> dict:
        return {
            'kind': 'coordinator',
            'seat': f'coordinator:{row.repository}:{row.objective}',
            'repository': row.repository,
            'objective': row.objective,
            'worktree': _norm_path(row.worktree),
            'run': row.run,
        }

    card_workers = {}  # Exact worker bindings also explain tabs beside a waiting job.
    mail_reader = lambda run_id, handle: _peek_coordinator_unread_mail(guard, run_id, handle)
    for obj in sorted(coord_rows, key=lambda o: (o.run in waiting_runs, o.repository, o.objective)):
        wt_key = _norm_path(obj.worktree)
        wt_group = wt_objectives.get(wt_key, ()) if wt_key and obj.run else ()
        is_ambiguous_wt = len(wt_group) > 1
        wt_conflicts = [_coord_conflict_rec(o) for o in wt_group] if is_ambiguous_wt else []

        run_group = run_objectives.get(obj.run, ()) if obj.run else ()
        role_run_group = role_runs_by_id.get(obj.run, ()) if obj.run else ()
        analyst_run_group = analyst_runs_by_id.get(obj.run, ()) if obj.run else ()
        is_ambiguous_run = bool(
            obj.run and (len(run_group) > 1 or role_run_group or analyst_run_group)
        )
        run_conflicts = (
            sorted(role_run_group, key=lambda r: (r['kind'], r['seat']))
            + sorted(analyst_run_group, key=lambda r: r['seat'])
            + [_coord_conflict_rec(o) for o in run_group]
            if is_ambiguous_run else []
        )
        others = same_seat.get((obj.repository, obj.objective))
        if obj.run in waiting_runs:
            # A shared folder is safe only when every connected agent belongs to a proved peer.
            peers = {s['handle']: s['seat'] for s in seats if s['kind'] == 'coordinator' and s['status'] == 'BACK'
                     and _same_path(s['worktree'], wt_key)}
            tabs = [t for t in terminals if t['connected'] and t['agent'] and _same_path(t['worktree'], wt_key)]
            if (not is_ambiguous_wt
                    and all(t['handle'] in peers or card_workers.get(t['handle']) in peers.values() for t in tabs)
                    and sum(w['host_id'] == 'local' and not w['is_archived'] and _same_path(w['path'], wt_key)
                            for w in worktrees) <= 1):
                project = obj.repository.rpartition('/')[2]
                waits = ', '.join(f'{w.type}:{w.value}' for w in obj.waits)
                seats.append(_seat('coordinator', f'coordinator:{obj.repository}:{obj.objective}',
                                   f'{obj.objective} · Waiting · PR #{obj.pr} · {waits}', 'HELD',
                                   reason='waiting_without_agent', project=project, worktree=wt_key, run=obj.run,
                                   objective=obj.objective, run_state='live', run_generation=run_reader(obj.run)['generation']))
                continue
        for row in _coordinator_rows(
                obj, terminals, native_terms, term_problem, worktrees, wt_problem, run_reader, worker_lookup,
                ambiguous_wt=is_ambiguous_wt, ambiguous_run=is_ambiguous_run,
                mail_reader=mail_reader, card_workers=card_workers,
                wt_conflicts=wt_conflicts, run_conflicts=run_conflicts):
            seat = _check_coordinator_launch(row, obj, launch_census)
            if others:
                seat['detail'] = '; '.join(filter(None, (seat['detail'], 'also holds ' + ', '.join(others))))
            if seat['status'] == 'BACK':
                seat['job_count'] = 1 + len(others or ())
            seats.append(seat)

    analyst_seats = []
    live_by_plan: dict[tuple[str, str], set[str]] = {}
    for ws_inst, records in by_ws_inst.items():
        plan = records[0]['studied_repo'], records[0]['task_slug']
        rows = [
            _check_analyst_launch(
                _classify_analyst(rec, terminals, all_handles, term_problem, worktrees, wt_problem, run_reader,
                                  pod_problem=analyst_pod_problems.get(id(rec))), rec, launch_census,
                guard, term_rt, native_terms)
            for rec in records
        ]
        handles = {row['handle'] for row in rows if row['status'] == 'BACK'}
        seat = rows[0]
        if len(rows) > 1 and (len(handles) != len(rows)
                              or any((rec['studied_repo'], rec['task_slug']) != plan for rec in records)):
            seat = _seat('analyst', f'analyst:{ws_inst}', f'analyst {ws_inst}', 'UNKNOWN',
                         reason='conflicting_analyst_records', workspace_instance_id=ws_inst)
        elif handles:
            live_by_plan.setdefault(plan, set()).update(handles)
        if for_card:
            seat['recorded_handle'] = records[0]['terminal']['handle']
        analyst_seats.append((plan, ws_inst, seat))

    for plan, _, seat in sorted(analyst_seats):
        handles = live_by_plan.get(plan, ())
        if seat['status'] == 'BACK' and len(handles) > 1:
            seat.update(status='DUPLICATE', reason='duplicate_no_winner', handle=None, incarnation=None,
                        siblings=sorted(handles), handles=sorted(handles),
                        next_step='Inspect Analyst launch receipts and handles in Orca; do not close blind.')
        seats.append(seat)

    if terminals is not None:
        analysts_path = str(coord.analysts_root())
        for tab in sorted((t for t in terminals if t['connected'] and t['agent']
                           and _same_path(t['worktree'], analysts_path) and t['worktree_id'] not in known_analyst_ws_ids),
                          key=lambda t: (str(t['worktree_id'] or ''), t['handle'])):
            seats.append(_seat('analyst', f'analyst:unattributable:{tab["handle"]}',
                               f'analyst unattributable ({tab["handle"]})', 'UNKNOWN',
                               reason='unattributable_analyst_tab', worktree=analysts_path,
                               workspace_id=tab['worktree_id'], handles=[tab['handle']],
                               next_step='Inspect unattributable Lab tab in Orca; do not close blind.'))

    mixed_rt = (any(info.get('state') == 'mixed_runtime' for info in run_cache.values())
                or workers_state.get('problem') == 'mixed_runtime' or wt_problem == 'mixed_runtime')
    for item in seats:
        if item['kind'] != 'coordinator' and item['run'] and item['status'] in ('BACK', 'DRIFTED'):
            told = _mail_fields(mail_reader(item['run'], item['run_holder']), 'This seat', 'check its tab')
            item.update({key: value for key, value in told.items() if not item.get(key)})
    counts = {status: 0 for status in STATUSES}
    for item in seats:
        if ((mixed_rt or guard.halted) and item['kind'] == 'coordinator'
                and (item['status'] in ('BACK', 'DUPLICATE') or item['owner'] is not None
                     or item['reason'] == 'waiting_without_agent')):
            if item['reason'] == 'waiting_without_agent':
                item['label'] = f"coordinator {item['project']} {item['objective']}"
            item.pop('job_count', None)
            handles = list(dict.fromkeys(item['handles'] + ([item['handle']] if item['handle'] else [])))
            item.update(status='UNKNOWN', reason='mixed_runtime' if mixed_rt else 'read_cleanup_unknown',
                        handles=handles, owner=None, handle=None, pane_key=None, incarnation=None,
                        winner=None, siblings=[])
        counts[item['status']] = counts.get(item['status'], 0) + 1
    sources = {
        'roles': {'ok': role_scan['ok'], 'code': role_scan['code'], 'detail': role_scan['detail']},
        'terminals': {'ok': terminals is not None, 'code': None if terminals is not None else term_problem,
                      'detail': None if terminals is not None else (guard.detail if term_problem == 'read_cleanup_unknown' else term_problem),
                      'runtime': term_rt},
        'worktrees': {'ok': worktrees is not None, 'code': None if worktrees is not None else wt_problem,
                      'detail': None if worktrees is not None else (guard.detail if wt_problem == 'read_cleanup_unknown' else wt_problem),
                      'runtime': wt_rt},
        'pod': pod_source,
        'analysts': {'ok': analyst_scan['ok'], 'code': analyst_scan['code'], 'detail': analyst_scan['detail']},
    }
    unverified_settings = sum(seat.get('launch_settings') == 'unknown' for seat in seats)
    sources['claude_launch_settings'] = {
        'ok': not unverified_settings,
        'code': 'claude_launch_unverified' if unverified_settings else None,
        'detail': f'{unverified_settings} seat(s) without complete launch settings evidence' if unverified_settings else None,
    }
    rebind_unavailable = any(seat.get('reason') in ('rebind_native_unavailable', 'rebind_process_unverified')
                             for seat in seats)
    complete = (all(src['ok'] for src in sources.values()) and counts['UNKNOWN'] == 0
                and not guard.halted and not rebind_unavailable)
    return {
        'schema': SCHEMA, 'read_only': True, 'ok': complete, 'complete': complete,
        'runtime': term_rt if (term_rt and not mixed_rt and not guard.halted and (wt_rt is None or wt_rt == term_rt)) else None,
        'counts': counts, 'sources': sources, 'seats': seats,
        **({'workers': card_workers, 'endpoints': {h: maint.card_endpoint(t) for h, t in native_terms.items()}}
           if for_card else {}),
        'old_workers': (workers_state['value'] or {}).get('old', []),
    }


def _inactive_seats(report, rows, census):
    """Match seats against the card's complete, process-reconciled Orca inventory."""
    sources = report.get('sources') or {}
    required = ('terminals', 'roles', 'worktrees', 'pod', 'analysts', 'claude_launch_settings')
    if not report.get('runtime') or not all(sources.get(key, {}).get('ok') is True for key in required):
        return []
    candidates = []
    for seat in rows:
        # An absent coordinator may have a readable Run but no holder. A missing
        # lead Run is a positive run_not_found reply, unlike a failed Run read.
        if seat['status'] == 'UNKNOWN':
            # Lead handles also include plain shells. Coordinator handles here
            # are unverified agent tabs left after exact worker subtraction.
            if seat['kind'] == 'coordinator' and seat.get('handles'):
                continue
            if (seat['kind'], seat.get('run_state'), seat.get('reason')) not in (
                    ('coordinator', 'live', 'coordinator_association_unproved'),
                    ('coordinator', 'live', 'coordinator_workspace_missing'),
                    ('lead', 'ended', 'rebind_native_unavailable')):
                continue
        elif seat['status'] not in ('HELD', 'OWED', 'CLOSED'):
            continue
        # A proved provider or duplicate in the report is positive evidence even
        # if its tab disappears before the card census.
        if seat.get('handle') or not os.path.isabs(seat.get('worktree') or ''):
            continue
        if seat['kind'] in ('lead', 'director'):
            expected = roles.placement(seat['kind'], seat['project'])['worktree']
            if not _same_path(expected, seat['worktree']):
                continue
        candidates.append(seat)
    if not candidates:
        return []

    snapshot = census()
    sessions = snapshot.get('rows')
    if (snapshot.get('down') is not False or snapshot.get('runtime') != report['runtime']
            or not isinstance(sessions, list) or len(sessions) != snapshot.get('count')):
        raise maint.DrainCensusError('The seat report and session census could not be matched.')
    handles, paths = set(), {}
    for session in sessions:
        if session['sleeping'] is True or session['agent'] is None:
            continue
        if not os.path.isabs(session['worktree'] or ''):
            raise maint.DrainCensusError('A running agent has no verified worktree.')
        handles.add(session['handle'])
        paths.setdefault(_norm_path(session['worktree']), set()).add(session['handle'])

    # _classify_analyst checks every connected pane in the workspace, including
    # helpers. Only the Analyst itself is named by the seat's handle.
    live_labs = {r['workspace_id'] for r in rows
                 if r['kind'] == 'analyst' and r['status'] in ('BACK', 'DRIFTED') and r.get('handle')}

    def other_agent(seat, handle):
        before = report.get('endpoints', {}).get(handle)
        after = snapshot.get('endpoints', {}).get(handle)
        if (not before or before != after or not before['worktreeId']
                or before['executionHostId'] != 'local' or before['orphaned']):
            return False
        if seat['kind'] == 'coordinator':
            return report.get('workers', {}).get(handle) == seat['seat']
        return (seat['kind'] == 'analyst' and after['worktreeId'] in live_labs
                and seat.get('workspace_id') != after['worktreeId'])

    return [seat for seat in candidates
            if seat.get('run_holder') not in handles and seat.get('recorded_handle') not in handles
            and handles.isdisjoint(seat.get('handles') or ())
            and all(other_agent(seat, h) for h in paths.get(_norm_path(seat['worktree']), ()))]


def check_seats_startable(*, store=None, native=None, analyst_status_root=None, census=None) -> dict:
    """R1 pre-card check. Only a proved absence can turn a blocker into a notice."""
    report = build_report(store=store, native=native, analyst_status_root=analyst_status_root, for_card=True)
    rows = [r for r in report.get('seats') or () if isinstance(r, dict)]
    fmt = lambda r: {'seat': r.get('seat') or r.get('label') or 'unknown', 'label': r.get('label') or r.get('seat') or 'unknown',
                     'status': r.get('status'), 'reason': r.get('reason') or 'unstartable', 'detail': r.get('detail') or ''}
    if census is None:
        shared = report.get('workers') or any(r.get('kind') == 'analyst' for r in rows)
        options = {'include_endpoints': True} if shared else {}
        census = lambda: maint.drain_census(store=store, **options)
    inactive = _inactive_seats(report, rows, census)
    # OWED meant empty at report time. A new or unidentified agent in the
    # card census invalidates that evidence even if there was no shell.
    unstartable = [fmt(r) for r in rows if r.get('status') in ('HELD', 'UNKNOWN', 'DUPLICATE', 'OWED')
                   and r not in inactive]
    drifted = [fmt(r) for r in rows if r.get('status') not in ('HELD', 'UNKNOWN', 'DUPLICATE')
               and (r.get('status') == 'DRIFTED' or r.get('launch_settings') == 'drifted')]
    errors = [f"{k}: {v.get('code') or v.get('detail') or 'unreadable'}"
              for k, v in (report.get('sources') or {}).items() if isinstance(v, dict) and v.get('ok') is False]
    # build_report marks even one UNKNOWN incomplete. Only discount that flag
    # when all such seats were proved idle and all independent sources passed.
    complete = report.get('ok') is True and report.get('complete') is True
    if not complete and not errors and not unstartable and not any(r['status'] == 'UNKNOWN' for r in inactive):
        errors.append('seat report incomplete')
    return {'ok': not unstartable and not errors, 'inactive': [fmt(r) for r in inactive],
            'unstartable': unstartable, 'model_drifted': drifted, 'errors': errors}


def old_worker_lines(rows) -> list[str]:
    """One line for each worker that Orca still lists from an earlier start. It stops no seat."""
    return [f"- Worker of an earlier Orca start: {row.get('handle')} in {row.get('worktree_id')} (run={row.get('run')}). "
            'Its Run settles it; no seat waits for it.' for row in rows or ()]


UNPROVEN_BACK_LABEL = 'back, launch settings not proven'


def format_report(report: dict) -> str:
    """Concise human summary for Director, leads and operators; never prints close commands."""
    counts = report['counts']
    summary = ' · '.join(f'{name} {counts.get(name, 0)}' for name in STATUSES)
    lines = [f"Seat recovery report (runtime {report.get('runtime') or 'unknown'}): {summary}"]
    for name, src in report['sources'].items():
        if not src['ok']:
            lines.append(f'Source {name}: unavailable ({src["code"]}: {src["detail"]})')
    if report.get('seat_return'):
        lines.append('Seats after the Orca start: ' + report['seat_return'])
    lines.extend(old_worker_lines(report.get('old_workers')))
    if not report['seats']:
        lines.append('No recorded seats found.')
    for seat in report['seats']:
        unproven_back = seat['status'] == 'BACK' and seat.get('launch_settings') == 'unknown'
        status_text = UNPROVEN_BACK_LABEL if unproven_back else f"{seat['status']:<9}"
        parts = [f"- {status_text} {seat['label']}"]
        if seat['status'] == 'BACK' and seat.get('handle'):
            parts.append(f"handle={seat['handle']}")
        elif seat['status'] == 'TWIN':
            parts.append(f"handle={seat['handle']} pane={seat['pane_key']} incarnation={seat['incarnation']}")
            parts.append('(inspect only)')
        elif seat['status'] == 'DUPLICATE':
            parts.append(f"winner={seat['winner'] or 'none'}")
            if seat['siblings']:
                parts.append('siblings=' + ','.join(seat['siblings']))
            parts.append('(inspect only)')
        elif seat.get('handles'):
            parts.append('handles=' + ','.join(seat['handles']) + ' (inspect only)')
        if seat.get('run'):
            parts.append(f"run={seat['run']}")
        if seat.get('job_count'):
            parts.append(f"job_count={seat['job_count']}")
        if seat.get('jobs'):
            parts.append('jobs=' + ','.join(seat['jobs']))
        if seat.get('owner'):
            owner = seat['owner']
            parts.append(f"owner={owner['handle']} pane={owner['pane_key']} incarnation={owner['incarnation']}")
        if seat.get('stalled'):
            mins = seat.get('oldest_unread_minutes')
            cnt = seat.get('unread_mail_count') or 0
            parts.append(f"STALLED(unread_mail={cnt},age={mins}m)")
        if seat.get('unread_mail'):
            parts.append(f"unread_mail={seat['unread_mail']}")
        if seat.get('reason'):
            parts.append(f"reason={seat['reason']}")
        if seat['status'] == 'DRIFTED':
            parts.append(seat['detail'])
        if seat.get('launch_settings') == 'unknown' and not unproven_back:
            parts.append('launch settings unverified')
        parked_lead = seat['kind'] == 'lead' and seat.get('record_state') == 'parked'
        if parked_lead:
            parts.append('parked')
        if seat.get('detail') and (seat.get('reason') == 'rebind_native_unavailable'
                                   or (seat['status'] == 'UNKNOWN' and seat['kind'] == 'coordinator')
                                   or (parked_lead and seat['status'] != 'DRIFTED')):
            parts.append(f"detail={seat['detail']}")
        if seat.get('next_step'):
            parts.append(f"next: {seat['next_step']}")
        for warning in seat.get('warnings', ()):
            parts.append(f"warning: {warning}")
        lines.append('  '.join(parts))
    lines.append('Read-only report. Use handles to inspect the named seats and follow the recovery guidance.')
    return '\n'.join(lines)


def main(argv=None, *, store=None, native=None, analyst_status_root=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    ap = argparse.ArgumentParser(prog='omctl tasks roles report')
    ap.add_argument('--json', action='store_true', help='Emit machine-readable JSON on stdout.')
    args = ap.parse_args(argv)
    if store is None and os.geteuid() != 0:
        from ce_dev.model import Refused
        cmd = 'sudo omctl tasks roles report' + (' --json' if args.json else '')
        raise Refused(f'Role records are root-owned and require sudo. Run: {cmd}')
    report = build_report(store=store, native=native, analyst_status_root=analyst_status_root)
    try:
        report['seat_return'] = restart.recovery_status(st.Store() if store is None else store)
    except (OSError, ValueError, KeyError, TypeError, st.StoreError) as error:
        report['seat_return'] = f'The result of the last Orca start could not be read ({type(error).__name__}).'
    print(json.dumps(report, ensure_ascii=False, sort_keys=True) if args.json else format_report(report))
    return 0 if report['complete'] else 1


def _normal_seat_routes(role: str) -> tuple[dict, ...]:
    if role == 'director':
        return (roles.default_route('director', 'os'),)
    if role == 'coordinator':
        return tuple(roles.COORDINATOR_DEFAULT_ROUTES)
    return tuple(roles.ANALYST_DEFAULT_ROUTES) if role == 'analyst' else ()


def _is_normal_seat_route(role: str, route: dict) -> bool:
    return any(route == normal for normal in _normal_seat_routes(role))


def _format_route(route: dict) -> str:
    return f"{route['agent']}/{route['model']}/{route['effort']}"


def _parse_route_spec(value) -> dict:
    from ce_dev.model import Refused
    if isinstance(value, dict):
        parsed = roles._route(value)
    elif isinstance(value, str) and len(value.strip().split('/')) == 3:
        agent, model, effort = value.strip().split('/')
        parsed = roles._route({'agent': ce_agents.normalize(agent), 'model': model, 'effort': effort})
    else:
        parsed = None
    if parsed is None or parsed['agent'] not in roles.SUPPORTED_AGENTS:
        raise Refused('Route must be AGENT/MODEL/EFFORT with a supported agent, valid model and valid effort.')
    return parsed


def _parse_exact_issue(value) -> tuple[str, int, str] | None:
    match = _EXACT_ISSUE_RE.fullmatch(value.strip()) if isinstance(value, str) else None
    if not match or '..' in match.group(2):
        return None
    repo, number = f'{match.group(1).lower()}/{match.group(2).lower()}', int(match.group(3))
    return repo, number, f'{repo}#{number}'


def _valid_seat(role, seat) -> bool:
    return (role in EXCEPTION_ROLES and isinstance(seat, str) and _SEAT_ID_RE.fullmatch(seat) is not None
            and '..' not in seat and (role != 'director' or seat == 'director'))


def record_seat_exception(role: str, seat: str, route, issue: str, *,
                          reason: str | None = None, store=None, native=None) -> dict:
    """Atomically record one annotation-only issue-bound seat exception in protected OS state."""
    from ce_dev.model import Refused
    from ce_work import analyst_plans
    if not _valid_seat(role, seat):
        raise Refused('Seat exception requires role in (director, coordinator, analyst) and a valid seat identity (exact "director" for director).')
    route_dict = _parse_route_spec(route)
    if _is_normal_seat_route(role, route_dict):
        raise Refused(f'Route {_format_route(route_dict)} is a normal configured or permanent fallback route for {role}.')
    parsed_issue = _parse_exact_issue(issue)
    if parsed_issue is None:
        raise Refused('Issue must be an exact GitHub issue reference in owner/repo#N form.')
    clean_reason = None
    if reason is not None:
        clean_reason = reason.strip() if isinstance(reason, str) else ''
        if not clean_reason or len(clean_reason) > 200 or '\n' in clean_reason or '\r' in clean_reason or not clean_reason.isprintable():
            raise Refused('Reason must be non-empty single-line printable text (at most 200 characters).')
    entry = {
        'role': role, 'seat': seat, 'route': route_dict, 'issue': parsed_issue[2],
        'reason': clean_reason, 'recorded_at': c.iso_now().isoformat(timespec='seconds'), 'recorded_by': 'operator',
    }
    ref = parsed_issue[:2]
    guard = _NativeGuard(native or pod_fam.Native('os', store=store))
    gh_state, _, closure_id = analyst_plans.github_issue_lifecycles([ref], guard.call).get(ref, (None, None, None))
    if gh_state != 'OPEN':
        raise Refused(f'GitHub must confirm that {parsed_issue[2]} is open before recording an exception.')
    entry['last_closure_at_recording'] = closure_id

    def mutate(state: dict):
        raw = state.get('seat_exceptions')
        if raw is not None and not isinstance(raw, list):
            raise Refused('Stored seat_exceptions field in protected OS state is malformed.')
        rows = [item for item in (raw or ())
                if not (isinstance(item, dict) and item.get('role') == role and item.get('seat') == seat)]
        if len(rows) >= MAX_SEAT_EXCEPTIONS:
            raise Refused(f'Seat exception limit ({MAX_SEAT_EXCEPTIONS}) reached in protected OS state.')
        rows.append(entry)
        rows.sort(key=lambda r: (str(r.get('role', '')), str(r.get('seat', ''))) if isinstance(r, dict) else ('', ''))
        state['seat_exceptions'] = rows

    try:
        (store or st.Store()).update_state(mutate)
    except Refused:
        raise
    except (st.ControlStateError, st.StoreError, OSError) as exc:
        raise Refused(f'Could not persist seat exception in protected OS state: {exc}') from None
    return dict(entry, route_text=_format_route(route_dict))


def _read_pod_temporary(guard: _NativeGuard) -> tuple[dict, list | None, list | None, list]:
    """Read installed Pod 0.23.51 `pod models overlay list --json`, failing closed on missing/malformed data."""
    fail = lambda code, detail: ({'ok': False, 'code': code, 'detail': detail}, None, None, [])
    rc, raw, _ = guard.call(guard.native.hb.pod_command('models', 'overlay', 'list', '--json'), timeout=15, bounded_read=True)
    if guard.halted:
        return fail('read_cleanup_unknown', guard.detail or 'Native reads halted.')
    if rc is None:
        return fail('pod_unavailable', 'Pod did not answer overlay list read.')
    if rc == 127:
        try:
            if raw and ce_pod_reads.loads(raw) == {'status': 'unavailable', 'blocker': 'pod_executable_missing'}:
                return fail('pod_executable_missing', 'Pod launcher is not installed.')
        except (ValueError, RecursionError):
            pass
    if rc == 126:
        return fail('pod_launcher_blocked', 'Pod launcher could not be executed.')
    if rc != 0:
        return fail('pod_unavailable', f'Pod overlay list exited with {rc}.')
    data = ce_pod_reads.successful_status(rc, raw)
    if data is None:
        return fail('pod_temporary_unreadable', 'Pod overlay list output was not valid JSON.')
    if data.get('schema') != POD_MODELS_SCHEMA or not ({'schema', 'overlays', 'temporary'} <= set(data) <= {'schema', 'overlays', 'temporary', 'notes'}):
        return fail('pod_temporary_malformed', 'Pod overlay list schema or keys did not match pod-models/v1.')
    overlays, temporary, notes = data['overlays'], data['temporary'], data.get('notes', [])
    ov_ok = lambda o: (isinstance(o, dict) and 'ended_at' not in o and o.get('kind') in _POD_OVERLAY_KINDS
                       and all(isinstance(o.get(k), str) and bool(o[k]) for k in ('name', 'scope', 'until')))
    tmp_ok = lambda t: (isinstance(t, dict) and (_POD_TEMPORARY_REQUIRED <= set(t) <= _POD_TEMPORARY_ALLOWED)
                        and all(isinstance(t[k], str) and bool(t[k]) for k in ('kind', 'what', 'scope', 'until'))
                        and all(t[k] is None or isinstance(t[k], str) for k in ('why', 'who', 'since'))
                        and ('name' not in t or (isinstance(t['name'], str) and bool(t['name'])))
                        and ('ttl' not in t or t['ttl'] is None or type(t['ttl']) is int))
    if (not isinstance(overlays, list) or len(overlays) > 512 or not all(ov_ok(o) for o in overlays)
            or not isinstance(temporary, list) or len(temporary) > 512 or not all(tmp_ok(t) for t in temporary)
            or not isinstance(notes, list) or len(notes) > 128 or not all(isinstance(n, str) for n in notes)):
        return fail('pod_temporary_malformed', 'Pod overlay list contained malformed active entries.')
    rc, raw, _ = guard.call(guard.native.hb.pod_command('config', '--json'), timeout=15, bounded_read=True)
    if guard.halted:
        return fail('read_cleanup_unknown', guard.detail or 'Native reads halted.')
    config = ce_pod_reads.successful_status(rc, raw) or {}
    if config.get('status') == 'absent':
        return fail('pod_config_absent', 'Pod preferences are absent.')
    if config.get('status') != 'ok':
        return fail('pod_config_unavailable', 'Pod preferences could not be verified.')
    return {'ok': True, 'code': None, 'detail': None}, overlays, temporary, notes


def build_temporary_report(*, store=None, native=None) -> dict:
    """Build the strictly read-only combined view of OS seat exceptions and Pod temporary rules."""
    from ce_work import analyst_plans

    guard = _NativeGuard(native or pod_fam.Native('os'))
    raw_rows, exc_source = None, {'ok': True, 'code': None, 'detail': None}
    try:
        field = (store or st.Store()).state().get('seat_exceptions', [])
    except (st.ControlStateError, st.StoreError, OSError, ValueError) as exc:
        exc_source = {'ok': False, 'code': 'seat_exceptions_unreadable', 'detail': str(exc)}
    else:
        if isinstance(field, list) and len(field) <= MAX_SEAT_EXCEPTIONS:
            raw_rows = field
        else:
            exc_source = {'ok': False, 'code': 'seat_exceptions_malformed', 'detail': 'Stored seat_exceptions is malformed.'}

    def exc_row(role, seat, route, issue, issue_state, status, reason, row, until):
        return {
            'source': 'omctl', 'kind': 'seat_exception', 'role': role, 'seat': seat,
            'route': route, 'route_text': _format_route(route), 'issue': issue,
            'issue_state': issue_state, 'status': status, 'reason': reason,
            'recorded_at': row.get('recorded_at'), 'recorded_by': row.get('recorded_by'), 'until': until,
        }

    valid_records, listed_exceptions, issue_refs, malformed = [], [], set(), 0
    for row in (raw_rows or ()):
        role, seat = (row.get('role'), row.get('seat')) if isinstance(row, dict) else (None, None)
        route = roles._route(row.get('route')) if isinstance(row, dict) else None
        if not isinstance(row, dict) or not _valid_seat(role, seat) or route is None or route['agent'] not in roles.SUPPORTED_AGENTS:
            malformed += 1
            continue
        if _is_normal_seat_route(role, route):
            continue
        parsed_issue = _parse_exact_issue(row.get('issue'))
        if parsed_issue is None:
            malformed += 1
            raw_issue = row.get('issue') if isinstance(row.get('issue'), str) else None
            listed_exceptions.append(exc_row(role, seat, route, raw_issue, 'UNKNOWN', 'unknown', 'issue_reference_invalid', row, 'unknown'))
            continue
        try:
            recorded_at = datetime.datetime.fromisoformat(row['recorded_at'])
            if recorded_at.tzinfo is None:
                raise ValueError('Missing timezone')
        except (KeyError, TypeError, ValueError):
            malformed += 1
            listed_exceptions.append(exc_row(role, seat, route, parsed_issue[2], 'UNKNOWN', 'unknown',
                                             'recorded_time_invalid', row, f'closed:{parsed_issue[2]}'))
            continue
        valid_records.append((dict(row, route=route), parsed_issue, recorded_at))
        issue_refs.add((parsed_issue[0], parsed_issue[1]))
    if malformed:
        exc_source = {'ok': False, 'code': 'seat_exceptions_malformed',
                      'detail': f'{malformed} seat exception record(s) failed validation.'}

    issue_history = analyst_plans.github_issue_lifecycles(issue_refs, guard.call) if issue_refs else {}
    ended_count = missing_gh = 0
    for row, (repo, number, canonical_issue), recorded_at in valid_records:
        gh_state, closed_at, closure_id = issue_history.get((repo, number), (None, None, None))
        baseline_closure = row.get('last_closure_at_recording')
        closed_since = closed_at is not None and closed_at >= recorded_at and closure_id != baseline_closure
        if gh_state == 'CLOSED' or closed_since:
            ended_count += 1
        elif gh_state == 'OPEN':
            listed_exceptions.append(exc_row(row['role'], row['seat'], row['route'], canonical_issue,
                                             'OPEN', 'active', row.get('reason'), row, f'closed:{canonical_issue}'))
        else:
            missing_gh += 1
            listed_exceptions.append(exc_row(row['role'], row['seat'], row['route'], canonical_issue,
                                             'UNKNOWN', 'unknown', 'github_issue_state_unavailable', row, f'closed:{canonical_issue}'))

    gh_source = (
        {'ok': False, 'code': 'read_cleanup_unknown', 'detail': guard.detail or 'Native reads halted.'}
        if guard.halted and issue_refs else
        {'ok': False, 'code': 'github_issue_state_unavailable',
         'detail': f'GitHub state unavailable or malformed for {missing_gh} issue(s).'}
        if missing_gh else {'ok': True, 'code': None, 'detail': None}
    )
    pod_source, pod_overlays, pod_temporary, pod_notes = _read_pod_temporary(guard)
    seat_exceptions_out = None if raw_rows is None else listed_exceptions
    items = [
        {'source': 'omctl', 'kind': 'seat_exception', 'status': exc['status'],
         'what': f"{exc['role']} {exc['seat']} -> {exc['route_text']}", 'scope': exc['seat'],
         'why': exc['reason'], 'who': exc['recorded_by'], 'since': exc['recorded_at'], 'until': exc['until'],
         'role': exc['role'], 'seat': exc['seat'], 'route': exc['route'],
         'issue': exc['issue'], 'issue_state': exc['issue_state']}
        for exc in (seat_exceptions_out or ())
    ] + [{'source': 'pod', 'status': 'active', **item} for item in (pod_temporary or ())]
    unknown_count = sum(1 for exc in (seat_exceptions_out or ()) if exc['status'] == 'unknown')
    sources = {'seat_exceptions': exc_source, 'github': gh_source, 'pod': pod_source}
    complete = all(src['ok'] for src in sources.values()) and unknown_count == 0 and not guard.halted
    return {
        'schema': TEMPORARY_SCHEMA, 'read_only': True, 'ok': complete, 'complete': complete, 'sources': sources,
        'counts': {
            'seat_exceptions': None if seat_exceptions_out is None else len(seat_exceptions_out),
            'unknown_seat_exceptions': None if seat_exceptions_out is None else unknown_count,
            'ended_seat_exceptions': None if seat_exceptions_out is None else ended_count,
            'pod_overlays': None if pod_overlays is None else len(pod_overlays),
            'pod_temporary': None if pod_temporary is None else len(pod_temporary),
            'total': len(items),
        },
        'seat_exceptions': seat_exceptions_out, 'pod_overlays': pod_overlays,
        'pod_temporary': pod_temporary, 'pod_notes': pod_notes, 'items': items,
    }


def format_temporary_report(report: dict) -> str:
    counts = report['counts']
    fmt_n = lambda k: '?' if counts[k] is None else counts[k]
    lines = [f"Temporary rules: {fmt_n('seat_exceptions')} seat exception(s) · "
             f"{fmt_n('unknown_seat_exceptions')} unknown · {fmt_n('pod_temporary')} Pod temporary"]
    lines += [f'Source {name}: unavailable ({src["code"]}: {src["detail"]})'
              for name, src in report['sources'].items() if not src['ok']]
    if report['seat_exceptions'] is None:
        lines.append('OS seat exceptions: unavailable (not empty)')
    elif report['seat_exceptions']:
        lines.append('OS seat exceptions:')
        for exc in report['seat_exceptions']:
            tag = 'ACTIVE ' if exc['status'] == 'active' else 'UNKNOWN'
            state_txt = exc['issue_state'] if exc['status'] == 'active' else f"UNKNOWN: {exc['reason']}"
            tail = [f"reason={exc['reason']}"] if exc['status'] == 'active' and exc.get('reason') else []
            lines.append('  '.join([f"- {tag} {exc['role']} {exc['seat']}", f"route={exc['route_text']}",
                                    f"issue={exc['issue']} ({state_txt})", *tail]))
    if report['pod_temporary'] is None:
        lines.append('Pod temporary settings: unavailable (not empty)')
    elif report['pod_temporary']:
        lines.append('Pod temporary settings:')
        for item in report['pod_temporary']:
            tail = [f"why={item['why']}"] if item.get('why') else []
            lines.append('  '.join([f"- {item['kind']}  {item['what']}", f"scope={item['scope']}", f"until={item['until']}", *tail]))
    if report['seat_exceptions'] == [] and report['pod_temporary'] == []:
        lines.append('No active OS seat exceptions or Pod temporary settings.')
    return '\n'.join(lines)


def temporary_main(argv=None, *, store=None, native=None) -> int:
    from ce_dev.model import Refused, Usage
    ap = argparse.ArgumentParser(prog='omctl tasks roles temporary', allow_abbrev=False)
    ap.add_argument('--json', action='store_true', help='Emit machine-readable JSON on stdout.')
    ap.add_argument('--record', action='store_true', help='Record one annotation-only seat-route exception.')
    ap.add_argument('--role', help='Seat role.')
    ap.add_argument('--seat', help='Seat identity.')
    ap.add_argument('--route', help='AGENT/MODEL/EFFORT.')
    ap.add_argument('--issue', help='Exact owner/repo#N.')
    ap.add_argument('--reason', help='Optional single-line reason.')
    args, unknown = ap.parse_known_args(list(sys.argv[1:] if argv is None else argv))
    if unknown:
        raise Usage('Unrecognized option for the temporary rules command.', 'Run: omctl help tasks roles temporary')
    if not args.record and any(val is not None for val in (args.role, args.seat, args.route, args.issue, args.reason)):
        raise Usage('--role, --seat, --route, --issue and --reason require --record.', 'Run: omctl help tasks roles temporary')
    if args.record and any(val is None for val in (args.role, args.seat, args.route, args.issue)):
        raise Usage('--record requires --role, --seat, --route and --issue.', 'Run: omctl help tasks roles temporary')
    if store is None and os.geteuid() != 0:
        cmd = 'sudo omctl tasks roles temporary' + (' --record ...' if args.record else '') + (' --json' if args.json else '')
        raise Refused(f'Protected OS state is root-owned and requires sudo. Run: {cmd}')
    if args.record:
        saved = record_seat_exception(args.role, args.seat, args.route, args.issue, reason=args.reason,
                                      store=store, native=native)
        print(json.dumps({'schema': TEMPORARY_SCHEMA, 'recorded': True, 'exception': saved}, ensure_ascii=False, sort_keys=True)
              if args.json else f"Recorded seat route exception: {saved['role']} {saved['seat']} -> {saved['route_text']} (until closed:{saved['issue']})")
        return 0
    report = build_temporary_report(store=store, native=native)
    print(json.dumps(report, ensure_ascii=False, sort_keys=True) if args.json else format_temporary_report(report))
    return 0 if report['complete'] else 1
