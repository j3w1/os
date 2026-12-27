"""The OS Workboard's data (#362): the Director's board for j3w1, generated from OS's own records.

Work, release and agent rows are a projection of the reading the monitor's five-minute status refresh already makes
(ce_work.status.generate), plus the issues closed in the last week for the done lane. The board read checks Pod when
that snapshot contains unbound objectives. The one hand-kept state is j3w1's steps, in a private root file:
the owner-request socket writes it for the Director's verified tab, and
j3w1 writes it in process with sudo as the owner principal. The authenticated page also reads open owner cards.
`omctl tasks board build` writes local diagnostic datasets; /om reads the same page() conversion directly.
Everything here is display: it grants no operation authority.
"""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
import ctypes
import datetime as dt
import errno
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import shlex
import stat
import statistics
import sys
import time

import ce_admin_store as st
import ce_agents
from ce_browser_instances import MAIN as MAIN_BROWSER
import ce_core as c
from ce_work import parts as step_parts, status
import ce_pod_reads as pod_reads
from ce_admin_store import boottime_ns
from ce_owner_requests import Refused
from ce_reviewer_routes import reviewer_route

SCHEMA = 'ce-work-board/v2'
BOARD_SCHEMA = re.compile(r'[a-z0-9][a-z0-9._-]{0,63}(?:/[a-z0-9][a-z0-9._-]{0,31})?\Z')
LANES = ('you', 'now', 'paused', 'next', 'later', 'done', 'unknown')   # unknown: a source that places it is unread
DATASETS = ('work', 'releases', 'agents', 'steps', 'build')
FOLDER = c.HOME / '.cache/ce-dev/board'        # a regenerable cache beside hermes-relay; never task scratch
STEP_ID = re.compile(r'[a-z0-9][a-z0-9._-]{0,63}\Z')
ROW_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,99}#[1-9][0-9]{0,6}\Z')
LIMITS = {'title': 200, 'why': 300, 'expect': 300, 'from': 80, 'note': 300}
PARTS, STEP_BYTES = step_parts.MAX_PARTS, 8 * 1024    # a whole step as the socket sends it (non-ASCII escaped)
_RENAME_NOREPLACE = 1
OPEN_STEPS = 40                                    # 40 open steps of 8 KiB always fit one 512 KiB reply
KEEP_SECONDS, KEEP_SETTLED = 7 * 86400, 40         # a settled step stays visible a week; the 40 newest are kept
DONE_DAYS = 7
REPLY_BYTES = 512 * 1024                           # ce_admin.REPLY_LIMIT, measured as ce_peer.send_json sends it
PAGE_DONE_KEEP = 60                              # Keep the first page of Done work when making room for history.
CONTENT = ('title', 'why', 'parts', 'expect', 'from', 'release')
STORED_STEP_REQUIRED = frozenset({
    'id', 'title', 'why', 'parts', 'expect', 'from', 'by', 'created', 'status', 'closed', 'note',
})
STORED_STEP_SETTLED_REQUIRED = STORED_STEP_REQUIRED | frozenset({'closed_by'})
STORED_STEP_OPEN_ALLOWED = STORED_STEP_REQUIRED | frozenset({'release', 'updated'})
STORED_STEP_ALLOWED = STORED_STEP_SETTLED_REQUIRED | frozenset({'release', 'updated'})
STORED_STEP_STRINGS = frozenset({
    'title', 'why', 'expect', 'from', 'by', 'created', 'updated', 'closed', 'closed_by', 'note',
})
STORED_STEP_NONBLANK = ('title', 'why', 'from', 'by')
STORED_STEP_STATUSES = frozenset({'open', 'done', 'dropped'})
CHINA = dt.timezone(dt.timedelta(hours=8))
MONTHS = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')
ROLE_READBACKS = ('dev.roles.status', 'dev.roles.reconcile')
RECOVERY_GAP = 'Orca recovery records: unknown'
POD_RUNTIME = Path('/run/ce-admin')
POD_REUSE_NS = 6 * 10**9
POD_OBJECTIVE_READ_LIMIT = 16
POD_WORKER_SHOW_LIMIT = 8
ROLE_EVIDENCE_MAX = 200
WORKING_OUTPUT_MAX_AGE = 10 * 60
TIMELINE_ROWS = 200
TIMELINE_EVENTS = 16
TIMELINE_ASSIGNMENTS = 16
_TIMELINE_HOLD_STATES = frozenset({'blocked', 'needs-you', 'failed'})
_TIMELINE_REPORT_ACTIVE = frozenset({'working', 'in-review', 'blocked', 'needs-you', 'idle', 'failed'})
_TIMELINE_ORCA_ACTIVE = frozenset({'working', 'waiting', 'idle'})
_TIMELINE_WORK_ACTIVE = frozenset({'queued', 'recorded', 'sending', 'working', 'blocked', 'in-review', 'needs-you'})
_TIMELINE_OPERATION_ACTIVE = frozenset({'requested', 'planned', 'starting', 'running', 'cancel-requested'})
_TIMELINE_POD_STATE_RANK = {'in-review': 2, 'working': 1}
_TIMELINE_ASSIGNMENT_ROLES = {'implement': 'working', 'investigate': 'working', 'review': 'in-review'}
OWNER_CARD_LIMIT = 40
OWNER_ANSWER_LIMIT = 40
# Only the main browser controller can supply an owner answer.
OWNER_ANSWER_CGROUPS = frozenset({f'/ce.slice/{MAIN_BROWSER.slice}/{MAIN_BROWSER.unit("-controller")}'})
OWNER_CARD_BINDING_SECONDS = 3
OWNER_CARD_GAPS = {'partial': 'Owner cards: some current card evidence could not be verified',
                   'unavailable': 'Owner cards: current request records could not be read'}
ROLE_GUIDE = {'director': 'Director', 'lead': 'Repository lead', 'coordinator': 'Coordinator'}
RELEASE_HOSTS = ('dev',)
RELEASE_ISSUES = 24
RELEASE_HISTORY_UNAVAILABLE = 'Release history: unavailable in this snapshot'
POD_WAITS_OMITTED_GAP = 'Pod waits: items omitted to fit the reply'
POD_WAIT_WARNINGS = ('card not delivered',)
RELEASE_SOURCES = {
    'dev': {'verified': ('release.json', 'release-update-status.json', 'dev.release.install'),
            'observed': ('release.json',)},
}


line = status.line


def _list(value):
    return value if isinstance(value, list) else []


def _iso(seconds, *, timespec='seconds'):
    return dt.datetime.fromtimestamp(seconds, dt.timezone.utc).isoformat(timespec=timespec).replace('+00:00', 'Z')


_STEP_TIMESTAMP = re.compile(
    r'(?!0000)[0-9]{4}-[0-9]{2}-[0-9]{2}T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]'
    r'(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])\Z'
)


def _step_timestamp(value):
    """Strict ISO-8601 timestamp valid for Python (years 0001..9999), the writer (_iso), and JS Date.parse."""
    if not isinstance(value, str) or not _STEP_TIMESTAMP.fullmatch(value):
        return None
    try:
        parsed = dt.datetime.fromisoformat(value)
    except (ValueError, OverflowError):
        return None
    return parsed if parsed.tzinfo is not None else None


def _seconds(text):
    try:
        return dt.datetime.fromisoformat(str(text).replace('Z', '+00:00')).timestamp()
    except (ValueError, OverflowError):
        return None


def _bounded_dated(value, *, upper=10**15):
    """Finite positive epoch timestamp bounded before any float conversion or math.isfinite call."""
    if type(value) is int:
        return 0 < value <= upper
    return type(value) is float and math.isfinite(value) and 0 < value <= upper


def _recent_settlement(now, when):
    return when is not None and 0 <= now - when <= DONE_DAYS * 86400


def _closed_operation(row):
    return row.get('lane') == 'done' and st.OP_ID.fullmatch(str(row.get('id'))) is not None


def _repo(full):
    full = str(full or '')
    return full.split('/', 1)[1] if full.startswith(c.OWNER + '/') else full


def _url(value):
    value = str(value or '')
    return value if re.fullmatch(r'https://github\.com/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/(?:issues|pull)/[0-9]{1,7}', value) else ''


def _where(path):
    path = str(path or '')
    return '~' + path[len(str(c.HOME)):] if path.startswith(str(c.HOME) + '/') else line(path, 160)


def _utf8_where(path):
    """Display path helper that strips lone surrogates without coercing home-prefix matching."""
    path = str(path or '')
    if path.startswith(str(c.HOME) + '/'):
        return '~' + _valid_utf8_text(path[len(str(c.HOME)):])
    return _utf8_line(path, 160)


def _role_label(role):
    name = role.get('role')
    return ('Director' if name == 'director' else line(role.get('project'), 100) + ' lead' if name == 'lead'
            else 'Hermes Director (retired)' if name == 'director' else line(name, 40))


def _role_id(role):
    return line('role:' + str(role.get('project') or 'programme') + '/' + str(role.get('role')), 120)


def _orca_agent_id(path, pane):
    return line('orca:' + str(path) + ':' + str(pane), 300)


def _valid_folder_pane_parts(pane):
    from ce_coordinator_launch import _valid_clean_terminal_token

    if not isinstance(pane, str) or ':' not in pane:
        return None
    tab_part, leaf_part = pane.split(':', 1)
    if (not _valid_clean_terminal_token(tab_part, forbid_colon=True)
            or not _valid_clean_terminal_token(leaf_part, forbid_colon=True)):
        return None
    return tab_part, leaf_part


def _orca_folder_agent_id(worktree_id, pane):
    from ce_coordinator_launch import _valid_raw_workspace_id

    if not _valid_raw_workspace_id(worktree_id) or _valid_folder_pane_parts(pane) is None:
        raise ValueError('Invalid folder agent identity token')
    digest = sha256(f'{worktree_id}\0{pane}'.encode('utf-8')).hexdigest()[:32]
    return line('orca-folder:' + digest + ':' + pane, 300)


def _orca_folder_ps_id(worktree_id, pane, tree_index, agent_index):
    from ce_coordinator_launch import _valid_raw_workspace_id

    if _valid_raw_workspace_id(worktree_id) and _valid_folder_pane_parts(pane) is not None:
        digest = sha256(f'{worktree_id}\0{pane}\0{tree_index}\0{agent_index}'.encode('utf-8')).hexdigest()[:32]
        return line('orca-folder-ps:' + digest + ':' + pane, 300)
    return _orca_agent_id('folder-ps', f'{tree_index}:{agent_index}')


FOLDER_RECEIPT_PROBE_DIRS = 64
FOLDER_RECEIPT_PROBE_ENTRIES = 256
FOLDER_BLOCK_GAP = 'Folder analysts: unknown'
FOLDER_RESUMED_SEAT_LIMIT = 4
FOLDER_RESUMED_RECEIPT_SCAN_LIMIT = 32
FOLDER_RESUMED_SOURCE = 'resumed (unconfirmed)'


_is_valid_utf8 = status._is_valid_utf8
_valid_utf8_text = status._valid_utf8_text
_utf8_line = status._utf8_line
_folder_text = status._utf8_line


def _sanitize_folder_value(value):
    """Recursively ensure every string inside a folder seat record is valid UTF-8."""
    if isinstance(value, str):
        return _valid_utf8_text(value)
    if isinstance(value, dict):
        return {_valid_utf8_text(k) if isinstance(k, str) else k: _sanitize_folder_value(v)
                for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_folder_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_sanitize_folder_value(item) for item in value)
    return value


def _has_folder_analyst_receipts(*, remaining_budget=None):
    """Bounded check for at least one local folder `.analyst` receipt under OS's private status root."""
    from ce_coordinator_launch import ANALYSTS_STATUS_PROJECT
    from ce_roles_thin import CLAUDE_STATUS_DIR, status_directory

    if remaining_budget is not None and remaining_budget() < status.MIN_READ_SECONDS:
        return False
    try:
        base_fd = status_directory(CLAUDE_STATUS_DIR / ANALYSTS_STATUS_PROJECT)
    except (OSError, ValueError, KeyError, TypeError):
        return False
    dirs_scanned = 0
    entries_scanned = 0
    try:
        with os.scandir(base_fd) as entries:
            for entry in entries:
                entries_scanned += 1
                if entries_scanned > FOLDER_RECEIPT_PROBE_ENTRIES:
                    return False
                if remaining_budget is not None and remaining_budget() < status.MIN_READ_SECONDS:
                    return False
                if not entry.name.startswith('ws-'):
                    continue
                dirs_scanned += 1
                if dirs_scanned > FOLDER_RECEIPT_PROBE_DIRS:
                    return False
                try:
                    ws_fd = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                                    dir_fd=base_fd)
                except OSError:
                    continue
                try:
                    with os.scandir(ws_fd) as files:
                        for item in files:
                            entries_scanned += 1
                            if entries_scanned > FOLDER_RECEIPT_PROBE_ENTRIES:
                                return False
                            if remaining_budget is not None and remaining_budget() < status.MIN_READ_SECONDS:
                                return False
                            if item.name.endswith('.analyst'):
                                return True
                except OSError:
                    continue
                finally:
                    os.close(ws_fd)
    except OSError:
        return False
    finally:
        os.close(base_fd)
    return False


def _folder_seat_base(node, terminal, ident, *, observed_at, ps_state=None):
    """Construct authoritative folder seat fields purely from verified local terminal evidence (zero PS data unless ps_state given)."""
    state_val = ps_state if isinstance(ps_state, str) and ps_state in TAB_STATUS else 'unknown'
    row = {
        'id': _valid_utf8_text(node),
        'who': 'agent',
        'path': _folder_text(_where(ident['worktree_path']), 160),
        'agent': _folder_text(ident['provider'], 40),
        'state': state_val,
        'source': 'Orca terminal inventory',
        'tab_title': _folder_text(terminal.get('title'), 120),
        'handle': _folder_text(ident['handle'], 128),
    }
    output = terminal.get('lastOutputAt')
    if _bounded_dated(output, upper=10**15) and status._dated(observed_at) and 10**12 <= output <= observed_at * 1000:
        row.update(last_output_at=output / 1000, output_observed_at=observed_at)
    return row


def _analyst_worktree_id(path):
    return line('analyst-worktree:' + str(path), 300)


def _apply_agent_facts(agents, facts):
    seen = set()
    for agent in agents:
        ident = agent['id']
        seen.add(ident)
        values = facts.get(ident)
        if isinstance(values, dict) and values.get('_folder_seat') is not True:
            agent.update(values)
    for ident, values in facts.items():
        if (ident not in seen and isinstance(values, dict)
                and values.get('synthetic_agent') is True and values.get('_folder_seat') is not True):
            row = {key: value for key, value in values.items() if key != 'synthetic_agent'}
            row['id'] = ident
            agents.append(row)
            seen.add(ident)
    for ident, values in facts.items():
        if ident not in seen and isinstance(values, dict) and values.get('_folder_seat') is True:
            row = {key: value for key, value in values.items()
                   if key not in ('_folder_seat', 'synthetic_agent')}
            row['id'] = ident
            agents.append(row)
            seen.add(ident)


def role_catalogue():
    """Use the protected OWNER-AGENT table in both the installed kit and the source checkout."""
    root = Path(__file__).resolve().parents[2]
    guide = (root.parent if root.name == 'kit' else root) / 'docs/agents/ROLES.md'
    try:
        section = guide.read_text(encoding='utf-8').split('## Roles and fixed routes\n', 1)[1].split('\n## ', 1)[0]
        table = section.split('| Role | Route | Owns |\n|---|---|---|\n', 1)[1].split('\n\n', 1)[0]
        rows = [re.split(r'(?<!\\)\|', entry.strip('|')) for entry in table.splitlines()]
        if any(len(row) != 3 for row in rows):
            return []
        return [dict(zip(('role', 'route', 'owns'), (cell.strip().replace(r'\|', '|').replace('`', '').replace('**', '')
                                                   for cell in row))) for row in rows]
    except (OSError, IndexError, UnicodeError):
        return []


def _same_supported_agent(first, second):
    norm_first, norm_second = ce_agents.normalize(first), ce_agents.normalize(second)
    return ce_agents.is_agent(norm_first) and norm_first == norm_second


def _typed_route(value):
    value = status._dict(value)
    fields = {key: line(value[key], size) for key, size in (('agent', 40), ('model', 100), ('effort', 32))
              if isinstance(value.get(key), str)}
    if len(fields) != 3 or not all(fields.values()) or not ce_agents.is_agent(fields['agent']):
        return None
    fields['agent'] = ce_agents.normalize(fields['agent'])
    return fields


def _unknown_holder():
    return {'presence': 'unknown', 'state': 'unknown', 'agent': None, 'agent_id': None, 'state_source': None,
            'route': None, 'route_source': None, 'route_at': None, 'route_fresh_until': None}


def _complete_local_orca(data):
    """Validate complete local Orca worktree inventory; duplicate or remote paths map to None."""
    from ce_admin_fam_pod import complete_local_scope

    inventory = status._dict(data.get('orca'))
    trees = inventory.get('worktrees')
    runtime = inventory.get('runtime')
    complete = (isinstance(runtime, str) and bool(runtime) and isinstance(trees, list)
                and type(inventory.get('totalCount')) is int and inventory['totalCount'] == len(trees)
                and inventory.get('truncated') is False and complete_local_scope(inventory.get('hostScope'))
                and all(isinstance(t, dict) and isinstance(t.get('hostId'), str) and bool(t['hostId'])
                        and isinstance(t.get('path'), str) and bool(t['path']) for t in trees))
    locations, paths = {}, set()
    if complete:
        for tree in trees:
            path = tree['path']
            if path in paths:
                locations[path] = None
            elif tree['hostId'] == 'local':
                locations[path] = tree
            else:
                locations[path] = None
            paths.add(path)
    return complete, runtime, locations, paths


def _worktree_positively_empty(path, locations, paths):
    """True only when a complete local inventory either omits `path` or proves zero live/unverifiable terminals."""
    if path not in paths:
        return True
    tree = locations.get(path)
    return bool(
        tree and tree.get('terminalVerdict') == 'none' and tree.get('agents') == []
        and type(tree.get('liveTerminalCount')) is int and tree['liveTerminalCount'] == 0
        and type(tree.get('unverifiableTerminalCount')) is int and tree['unverifiableTerminalCount'] == 0
    )


def _running_role_binding_valid(role):
    """Exact persisted running standing-role binding required before positive local absence can be proved."""
    from ce_roles_thin import HANDLE, ROLES, RUN

    if (not isinstance(role, dict) or role.get('role') not in ROLES or role.get('state') != 'running'
            or role.get('host') != 'local' or role.get('pending') or role.get('exit_proof')):
        return False
    if any(not isinstance(role.get(k), str) or not role[k]
           for k in ('project', 'worktree', 'branch', 'incarnation', 'orca_runtime')):
        return False
    terminal, run = role.get('terminal'), role.get('run')
    if not isinstance(terminal, str) or not HANDLE.fullmatch(terminal):
        return False
    if not isinstance(run, str) or not RUN.fullmatch(run):
        return False
    effective = _typed_route(role.get('effective_route'))
    requested = _typed_route(role.get('requested_route'))
    if not (effective or requested):
        return False
    if effective and requested and effective['agent'] != requested['agent']:
        return False
    return True


def _reconcile_running_role_absence(role_evidence, role_rows, terminal_evidence):
    """Cross-check positive running-role absence against complete local terminal inventory when queried."""
    from ce_roles_thin import ROLES

    running_by_id = {}
    for role in _list(role_rows):
        if (isinstance(role, dict) and role.get('role') in ROLES
                and all(isinstance(role.get(k), str) and role[k] for k in ('project', 'worktree'))):
            ident = _role_id(role)
            running_by_id[ident] = None if ident in running_by_id else role
    complete = bool(isinstance(terminal_evidence, dict) and terminal_evidence.get('complete') is True)
    terminals = terminal_evidence.get('terminals') if complete else ()
    for row in _list(role_evidence):
        if not isinstance(row, dict):
            continue
        ident = row.get('id')
        holder = row.get('holder')
        if (not isinstance(ident, str) or not ident.startswith('role:')
                or row.get('configured_state') != 'running'
                or not isinstance(holder, dict) or holder.get('presence') != 'absent'):
            continue
        if not complete:
            holder['presence'] = 'unknown'
            continue
        role = running_by_id.get(ident)
        if not _running_role_binding_valid(role):
            holder['presence'] = 'unknown'
            continue
        if any(
            t.get('handle') == role['terminal']
            or t.get('incarnationId') == role['incarnation']
            or t.get('worktreePath') == role['worktree']
            for t in terminals
        ):
            holder['presence'] = 'unknown'


def _role_evidence(read, data, roles, coordinators, lookup, now, gaps, *, fixed_rows=None,
                   is_halted=None, on_cleanup_unknown=None, holder_unavailable=None,
                   state_since_out=None):
    """Display roles from records and attach only evidence from the exact current holder."""
    from functools import cache
    from ce_hermes_broker import ReadCleanupUnknown
    from ce_roles_thin import ROLES, STATES as ROLE_STATES, session_pattern
    from ce_shared_fmt import WORK_NAME
    from ce_work import status as passive

    complete, runtime, locations, paths = _complete_local_orca(data)
    unavailable_holders = holder_unavailable if holder_unavailable is not None else ()

    def passive_route(key, assigned, item, holder):
        return {}

    def evidence(ident, item, holder, *, record=False, task=None, pod_state=None, work_id=None,
                 lookup_failed=False, unique_worktree=True):
        assigned, project, path = item['role'], item['project'], item['worktree']
        configured = _typed_route(item.get('requested_route')) if record else None
        shown = _unknown_holder()
        tree = locations.get(path)
        if record and item['state'] == 'running':
            can_prove_absent = (
                complete
                and _running_role_binding_valid(item)
                and item['orca_runtime'] == runtime
                and unique_worktree
                and not lookup_failed
                and ident not in unavailable_holders
                and not (is_halted and is_halted())
                and _worktree_positively_empty(path, locations, paths)
            )
        else:
            can_prove_absent = (
                complete
                and item.get('orca_runtime') in (None, runtime)
                and (not record or item.get('host') in (None, 'local'))
                and _worktree_positively_empty(path, locations, paths)
            )
        if not holder and holder is not False and can_prove_absent:
            shown['presence'] = 'absent'
        if (holder and tree and holder[1] == runtime and type(tree.get('unverifiableTerminalCount')) is int
                and tree['unverifiableTerminalCount'] == 0):
            pane = holder[0]
            agent = pane.get('agentIdentity')
            activity = passive._pane(tree, {'tab': pane['tabId'], 'leaf': pane['leafId'], 'agent': agent})
            if pane.get('connected') is False:
                shown['presence'] = 'disconnected'
                if pod_state == 'ended':
                    shown.update(state='ended', state_source='pod-orca')
            elif activity and pane.get('connected') is True and sum(
                    isinstance(other, dict) and other.get('paneKey') == activity['paneKey']
                    for other in tree['agents']) == 1 and (
                    not record or configured and configured['agent'] == agent):
                agent_id = ident if record else _orca_agent_id(path, activity['paneKey'])
                shown.update(presence='connected', agent=line(agent, 40), agent_id=agent_id)
                state = activity.get('state')
                if isinstance(state, str) and state in (passive.STATES | set(TAB_STATUS)) - {'unknown'} and (
                        record or pod_state == state or pod_state == 'explained' and state in ('waiting', 'idle')):
                    shown.update(state=state, state_source='orca' if record else 'pod-orca')
                    if state_since_out is not None:
                        bound = _orca_activity_state_since(activity, now)
                        proof = (_holder_terminal_proof(pane, holder[1], path, item, record=record)
                                 if bound is not None else None)
                        if bound is not None and proof is not None:
                            state_since_out[agent_id] = None if agent_id in state_since_out else (bound, proof)
                        else:
                            state_since_out[agent_id] = None
                elif state_since_out is not None:
                    state_since_out[agent_id] = None
                if record:
                    route, at = _typed_route(item.get('effective_route')), item.get('route_observation')
                    session = item.get('provider_session')
                    if (route and route['agent'] == agent and status._dated(at) and 0 <= now - at <= passive.FRESH_SECONDS
                            and isinstance(session, str) and session_pattern(agent).fullmatch(session)):
                        shown.update(route=route, route_source='role-status', route_at=at,
                                     route_fresh_until=at + passive.FRESH_SECONDS)
                    else:
                        shown.update(passive_route('role:' + assigned + ':' + project, assigned, item, holder))
                elif task and isinstance(task.get('task'), str) and WORK_NAME.fullmatch(task['task']):
                    shown.update(passive_route('task:' + project + '/' + task['task'],
                                               assigned, item, holder))
        return {'id': ident, 'project': line(project, 100), 'assigned_role': assigned,
                'catalogue_role': ROLE_GUIDE.get(assigned), 'work_id': work_id,
                'configured_state': item['state'] if record else None, 'configured_route': configured, 'holder': shown}

    rows, named = list(fixed_rows or []), {}
    for role in (() if fixed_rows is not None else roles):
        if (isinstance(role, dict) and role.get('role') in ROLES and role.get('state') in ROLE_STATES
                and all(isinstance(role.get(k), str) and role[k] for k in ('project', 'worktree'))):
            ident = _role_id(role)
            named.setdefault(ident, []).append(role)
    worktree_counts = {}
    for records in named.values():
        if len(records) == 1 and records[0].get('state') != 'retired':
            wt = records[0]['worktree']
            worktree_counts[wt] = worktree_counts.get(wt, 0) + 1
    if len(rows) + len(named) + len(coordinators) > ROLE_EVIDENCE_MAX:
        gaps.append('Roles: some role evidence omitted at the board limit')
    ordered = sorted(named.items(), key=lambda item: item[1][0]['role'] != 'director')
    for ident, records in ordered[:ROLE_EVIDENCE_MAX]:
        if len(records) != 1:
            if 'Roles: ambiguous role record' not in gaps:
                gaps.append('Roles: ambiguous role record')
            continue
        role, = records
        holder = None
        lookup_failed = False
        if (complete and role['state'] == 'running' and role.get('host') == 'local'
                and not role.get('pending') and not role.get('exit_proof') and role.get('branch')
                and role.get('orca_runtime') == runtime and not (is_halted and is_halted())):
            try:
                holder = lookup(role)
            except ReadCleanupUnknown as error:
                if on_cleanup_unknown is not None:
                    on_cleanup_unknown(error)
                holder = None
                lookup_failed = True
            except Exception:
                if 'Role evidence: some holder reads unavailable' not in gaps:
                    gaps.append('Role evidence: some holder reads unavailable')
                holder = None
                lookup_failed = True
        unique_wt = worktree_counts.get(role['worktree']) == 1
        try:
            rows.append(evidence(ident, role, holder, record=True, lookup_failed=lookup_failed, unique_worktree=unique_wt))
        except Exception:
            if 'Role evidence: some holder reads unavailable' not in gaps:
                gaps.append('Role evidence: some holder reads unavailable')
            rows.append(evidence(ident, role, None, record=True, lookup_failed=True, unique_worktree=unique_wt))
    for item, task, seen, work_id in coordinators[:ROLE_EVIDENCE_MAX - len(rows)]:
        try:
            rows.append(evidence(item['id'], item, seen.get('holder'), task=task, pod_state=seen.get('state'), work_id=work_id))
        except Exception:
            if 'Role evidence: some holder reads unavailable' not in gaps:
                gaps.append('Role evidence: some holder reads unavailable')
    return rows


def _settle_command(ident):
    """A pasteable request for the exact record. The lead supplies the verified outcome and evidence."""
    return rf"""(
  printf 'Verified outcome (succeeded or failed): '
  IFS= read -r outcome
  printf 'Native evidence: '
  IFS= read -r evidence
  printf 'New reference suffix after a closed card (Enter to reuse the original): '
  IFS= read -r suffix
  jq -cn --arg op '{ident}' --arg outcome "$outcome" --arg evidence "$evidence" \
    --arg client_ref "resolve-{ident}-$outcome${{suffix:+-$suffix}}" '
    {{capability: "admin.resolve", args: {{$op, $outcome, $evidence}}, $client_ref,
     authority: {{card: ("Verified the native outcome for " + $op)}}}}' |
    omctl tasks operation request --json
)"""


def _pod_placement(row, task=None):
    if not row.run:
        return {'lane': 'paused', 'who': 'nobody', 'run': None, 'next': 'Waiting for a coordinator to take the objective.'}
    who = 'coordinator'
    next_line = 'Coordinator builds the fix. Review follows.'
    if row.pr:
        next_line = 'Coordinator takes the pull request through review and checks.'
    if row.unaccepted:
        next_line = 'Coordinator checks the assignment results before moving the work forward.'
    if task:
        actor = task.get('next_actor')
        phase = task.get('state')
        if actor in ('coordinator', 'lead', 'reviewer', 'director', 'owner'):
            label = 'j3w1' if actor == 'owner' else actor.capitalize()
            line_by_phase = {'queued': label + ' starts the work.',
                             'in-review': label + ' checks the candidate.',
                             'blocked': label + ' resolves the blocker.',
                             'needs-you': label + ' responds before work can continue.',
                             'done': label + ' closes the objective.'}
            if isinstance(phase, str) and phase in line_by_phase:
                who, next_line = actor, line_by_phase[phase]
            elif phase == 'working' and actor != 'coordinator':
                who, next_line = actor, label + ' takes the next action on this work.'
    return {'lane': 'now', 'who': who, 'run': row.run, 'next': next_line,
            **({'repo': task['project']} if task else {})}


def _work_bindings(read, gaps, *, state=None):
    from ce_pod_reads import key

    tasks = {}
    info = {'readable': False, 'malformed': False, 'ambiguous': set()}
    try:
        work = read('work')
        if not isinstance(work, list):
            raise ValueError('Unknown work source shape')
        info['readable'] = True
        fields = ('worktree', 'run', 'objective')
        for task in work:
            if isinstance(task, dict) and all(isinstance(task.get(name), str) for name in ('project', *fields)):
                binding = (key(c.OWNER + '/' + task['project']), *(task[name] for name in fields))
                if binding in tasks:
                    info['ambiguous'].add(binding)
                    if 'Work records: ambiguous binding' not in gaps:
                        gaps.append('Work records: ambiguous binding')
                tasks[binding] = None if binding in tasks else task
            else:
                info['malformed'] = True
    except (OSError, ValueError, st.StoreError, KeyError, Refused):
        gaps.append('Work records: unknown')
    if state is not None:
        state.update(info)
    return tasks


IDLE_GAP = 'Work status reports: some idle bindings could not be verified'
REPORT_GAP = 'Work status reports: some bindings could not be verified'


def _work_status(read, gaps, *, proved=None, retained=None, is_halted=None, on_cleanup_unknown=None):
    from ce_hermes_broker import ReadCleanupUnknown, Refusal as ObserveRefusal
    from ce_shared_fmt import AGENT_STATES

    try:
        reports = read('idle-reports')
        if not isinstance(reports, dict):
            raise ValueError('Unknown work status shape')
        observed = getattr(read, 'idle_reports_available', True) is not False
    except KeyError:
        reports, observed = {}, False
    except Exception:
        reports, observed = None, False
        gaps.append('Work status reports: unknown')
    if retained is not None and reports is not None:
        retained.update(reports)
    deadline = None
    verify = getattr(read, 'idle_sender', None)

    def lookup(ident, *, holder=None, allow_idle=True, **binding):
        nonlocal deadline
        if reports is None:
            return None
        if ident not in reports:
            return {}
        report = reports.get(ident)
        item = report.get('item') if isinstance(report, dict) else None
        if (not isinstance(item, dict) or item.get('id') != ident or report.get('state') not in AGENT_STATES
                or not all(isinstance(item.get(key), str) and item[key] for key in ('terminal', 'incarnation'))):
            if REPORT_GAP not in gaps:
                gaps.append(REPORT_GAP)
            return None
        if (not allow_idle and report.get('state') == 'idle'
                or not all(isinstance(value, str) and value and item.get(key) == value for key, value in binding.items())):
            return {}
        if holder:
            pane = holder[0]
            if item['terminal'] != pane['handle'] or item['incarnation'] != pane['incarnationId']:
                if REPORT_GAP not in gaps:
                    gaps.append(REPORT_GAP)
                return None
            if proved is not None and pane['connected']:
                proved[ident] = report
        elif holder is False and not (verify is not None and item.get('role') == 'coordinator'
                                      and item.get('pane_worktree')):
            return {}
        elif verify is not None:
            if is_halted and is_halted():
                current = None
            else:
                if deadline is None:
                    deadline = time.monotonic() + 8
                try:
                    current = verify(item, deadline)
                except ReadCleanupUnknown as error:
                    deadline = 0
                    current = None
                    if on_cleanup_unknown is not None:
                        on_cleanup_unknown(error)
                except ObserveRefusal:
                    deadline = 0
                    current = None
                if is_halted and is_halted() and on_cleanup_unknown is not None:
                    on_cleanup_unknown(None)
            gap = IDLE_GAP if report.get('state') == 'idle' else REPORT_GAP
            if current is None and gap not in gaps:
                gaps.append(gap)
            if current is not True:
                return {}
            if proved is not None:
                proved[ident] = report
        return report
    return lookup, observed


def _pod_item(row):
    from ce_pod_reads import NAME, key
    if not isinstance(row.worktree, str):
        return None
    path = Path(row.worktree)
    if (path.parent.parent != c.WORKTREES or str(path) != row.worktree or not NAME.fullmatch(path.name)
            or key(c.OWNER + '/' + path.parent.name) != key(row.repository)):
        return None
    project = path.parent.name
    return {'id': 'pod:' + project + '/' + row.objective, 'role': 'coordinator', 'project': project,
            'worktree': row.worktree, 'run': row.run, 'objective': row.objective}


def _unique_pod(rows, row, item):
    from ce_pod_reads import Problem, match

    if not item:
        return False
    repository = c.OWNER + '/' + item['project']
    try:
        return all(match(rows, repository=repository, **{key: item[key]}) == row
                   for key in ('objective', 'worktree', 'run') if item[key])
    except Problem:
        return False


def _listed_pod_objective(rows, row, item):
    """Verify the objective's identity even when its Run or worktree is shared."""
    if not item:
        return False
    try:
        return pod_reads.match(rows, repository=c.OWNER + '/' + item['project'], objective=row.objective) == row
    except pod_reads.Problem:
        return False


def _shared_pod_report_target(rows, row, item):
    if not item or not row.run:
        return False
    try:
        return pod_reads.report_target(rows, repository=c.OWNER + '/' + item['project'],
                                       worktree=row.worktree, objective=row.objective) == (row, True)
    except pod_reads.Problem:
        return False


def _same_repo_pod_scope(pod, row, repository):
    """True when `row` matches uniquely by objective in `repository` and every peer sharing its Run or worktree
    belongs to that exact repository."""
    try:
        if pod_reads.match(pod, repository=repository, objective=row.objective) != row:
            return False
    except pod_reads.Problem:
        return False
    return all(
        pod_reads._in(other, repository) and _pod_item(other) is not None
        for other in (pod or ())
        if not other.problem and (other.run == row.run or other.worktree == row.worktree)
    )


_OPEN_WORK_STATES = frozenset({
    'queued', 'recorded', 'sending', 'delivered', 'working', 'blocked', 'in-review', 'needs-you',
})


def _valid_work_lifecycle(task):
    if not isinstance(task, dict):
        return False
    if task.get('dropped') not in (None, False) or task.get('closed') not in (None, False):
        return False
    if 'state' in task:
        state = task['state']
        if not isinstance(state, str) or state not in _OPEN_WORK_STATES:
            return False
    return True


def _admitted_pod_target(pod, row, item, tasks, operations, rejected, open_pod_bindings, *, exact):
    from ce_pod_reads import key

    if not row.run or not row.branch or not item or item['id'] in rejected:
        return False
    repository = c.OWNER + '/' + item['project']
    if not _same_repo_pod_scope(pod, row, repository):
        return False

    def _valid_task_ownership(target_row, target_item, target_task, *, require_pod_objective):
        if not _valid_work_lifecycle(target_task):
            return False
        if (target_task.get('project') != target_item['project']
                or target_task.get('worktree') != target_row.worktree
                or target_task.get('run') != target_row.run
                or target_task.get('objective') != target_row.objective):
            return False
        if ((target_task.get('start_operation') is not None or target_task.get('terminal') is not None)
                and not _managed_start(dict(target_item, branch=target_row.branch), target_task, operations,
                                       require_pod_objective=require_pod_objective)):
            return False
        return True

    def _valid_peer(ref, *, forbidden_objectives):
        if ref[0] != binding[0] or ref[3] in forbidden_objectives:
            return None
        entry = open_pod_bindings.get(ref) if isinstance(open_pod_bindings, dict) else None
        if entry is None:
            return None
        peer_row, peer_item = entry
        if (peer_item['id'] in rejected or peer_item['project'] != item['project']
                or not _same_repo_pod_scope(pod, peer_row, repository)
                or not _valid_task_ownership(peer_row, peer_item, tasks.get(ref), require_pod_objective=True)):
            return None
        return peer_row, peer_item

    binding = (key(row.repository), row.worktree, row.run, row.objective)
    same_scope = [
        ref for ref in tasks
        if ref[1] == row.worktree or ref[2] == row.run
        or (ref[0] == binding[0] and ref[3] == row.objective)
    ]
    if binding in tasks and not _valid_task_ownership(row, item, tasks[binding], require_pod_objective=not exact):
        return False
    for ref in same_scope:
        if ref == binding:
            continue
        if exact:
            return False
        peer = _valid_peer(ref, forbidden_objectives=(row.objective,))
        if peer is None:
            return False
        peer_row, _peer_item = peer
        for peer_ref in tasks:
            if peer_ref in (binding, ref):
                continue
            if (peer_ref[1] == peer_row.worktree or peer_ref[2] == peer_row.run
                    or (peer_ref[0] == ref[0] and peer_ref[3] == peer_row.objective)):
                if _valid_peer(peer_ref, forbidden_objectives=(row.objective, peer_row.objective)) is None:
                    return False
    return True


_VALID_START_POD_STATES = frozenset({'started', 'open'})
_VALID_START_POD_STATUSES = frozenset({'observed', 'selection_required'})


def _validate_start_pod_links(op, pod, item, *, require_pod_objective=False):
    """Validate retained coordinator start `pod` and nested `links` state, worktree, and objective invariants."""
    from ce_admin_fam_pod import _start_objective

    if (pod.get('dropped') not in (None, False) or pod.get('closed') not in (None, False)
            or pod.get('failed_link') not in (None, False)
            or ('state' in pod and pod['state'] not in _VALID_START_POD_STATES)):
        return None
    links = pod.get('links')
    if (not isinstance(links, dict) or not isinstance(links.get('terminal'), dict)
            or not isinstance(links.get('run'), dict) or not isinstance(links.get('pod'), dict)
            or not isinstance(links['pod'].get('pod'), dict)):
        return None
    term_link, run_link, pod_outer = links['terminal'], links['run'], links['pod']
    for link_dict in (term_link, run_link, pod_outer):
        if 'state' in link_dict and link_dict['state'] != 'verified':
            return None
    if 'worktree' in links and links['worktree'] is not None:
        wt_link = links['worktree']
        if (not isinstance(wt_link, dict)
                or ('state' in wt_link and wt_link['state'] != 'verified')
                or ('path' in wt_link and (not isinstance(wt_link['path'], str) or wt_link['path'] != item.get('worktree')))
                or ('worktree' in wt_link and (not isinstance(wt_link['worktree'], str) or wt_link['worktree'] != item.get('worktree')))
                or ('branch' in wt_link and (not isinstance(wt_link['branch'], str) or wt_link['branch'] != item.get('branch')))):
            return None
    if 'prompt' in links and links['prompt'] is not None:
        prompt_link = links['prompt']
        if (not isinstance(prompt_link, dict)
                or ('state' in prompt_link and prompt_link['state'] != 'verified')
                or ('handle' in prompt_link and (not isinstance(prompt_link['handle'], str)
                                                or prompt_link['handle'] != term_link.get('handle')))):
            return None
    if (('worktree' in term_link and (not isinstance(term_link['worktree'], str) or term_link['worktree'] != item.get('worktree')))
            or ('branch' in term_link and (not isinstance(term_link['branch'], str) or term_link['branch'] != item.get('branch')))):
        return None
    pod_link = pod_outer['pod']
    if (pod_link.get('dropped') not in (None, False) or pod_link.get('closed') not in (None, False)
            or ('state' in pod_link and pod_link['state'] not in _VALID_START_POD_STATES)
            or ('status' in pod_link and pod_link['status'] not in _VALID_START_POD_STATUSES)
            or ('worktree' in pod_link and (not isinstance(pod_link['worktree'], str) or pod_link['worktree'] != item.get('worktree')))
            or ('branch' in pod_link and (not isinstance(pod_link['branch'], str) or pod_link['branch'] != item.get('branch')))
            or ('run' in pod_link and (not isinstance(pod_link['run'], str) or pod_link['run'] != item.get('run')))):
        return None
    link_objective = _start_objective(op)
    expected_objective = item.get('objective')
    if (not isinstance(expected_objective, str) or not pod_reads.NAME.fullmatch(expected_objective)
            or not isinstance(link_objective, str) or link_objective != expected_objective):
        return None
    if require_pod_objective or 'objective' in pod:
        pod_objective = pod.get('objective')
        if not isinstance(pod_objective, str) or pod_objective != expected_objective:
            return None
    return term_link


def _managed_start(item, task, operations, *, require_pod_objective=False):
    from ce_admin_fam_pod import STARTS
    from ce_work.status import _record_binding
    from ce_shared_fmt import ANALYST_KINDS

    if not _valid_work_lifecycle(task) or task.get('kind') in ANALYST_KINDS:
        return None
    ident = task.get('start_operation')
    found = [op for op in operations if isinstance(op, dict) and op.get('id') == ident]
    if not isinstance(ident, str) or not st.OP_ID.fullmatch(ident) or len(found) != 1:
        return None
    op = found[0]
    try:
        pod = op.get('pod')
        task_name = task.get('task')
        if (not isinstance(pod, dict)
                or op.get('state') != 'succeeded' or op.get('capability') not in STARTS
                or op.get('cancel') or op.get('dropped') not in (None, False)
                or pod.get('project') != item['project']
                or not isinstance(task_name, str) or not pod_reads._text(task_name, 128)
                or pod.get('task') != task_name):
            return None
        term_link = _validate_start_pod_links(op, pod, item, require_pod_objective=require_pod_objective)
        if term_link is None:
            return None
        handle = term_link.get('handle')
        incarnation = term_link.get('incarnation_id')
        if (not isinstance(handle, str) or not pod_reads._text(handle, 256)
                or not isinstance(incarnation, str) or not pod_reads._text(incarnation, 256)
                or not isinstance(task.get('terminal'), str) or task['terminal'] != handle):
            return None
        proof = _record_binding(task, {ident: op})
        raw_coord = pod.get('coordinator')
        if raw_coord is not None and not isinstance(raw_coord, str):
            return None
        raw_agent = proof.get('agent')
        if raw_agent is not None and not isinstance(raw_agent, str):
            return None
        agent = ce_agents.normalize(raw_agent or raw_coord)
        pod_coord = ce_agents.normalize(raw_coord) if raw_coord is not None else None
        if (not all(isinstance(item.get(k), str) and item[k] and proof.get(k) == item[k]
                    for k in ('worktree', 'run', 'branch'))
                or not isinstance(proof.get('terminal'), str) or proof['terminal'] != handle
                or not isinstance(proof.get('incarnation'), str) or proof['incarnation'] != incarnation
                or proof.get('host') != 'local' or agent not in ce_agents.AGENTS
                or pod_coord not in (None, agent)):
            return None
        return dict(item, terminal=proof['terminal'], incarnation=proof['incarnation'], agent=agent,
                    start_operation=ident)
    except (AttributeError, TypeError, ValueError, KeyError):
        return None


def _managed_start_from_operations(item, term, operations):
    """Match a unique succeeded retained coordinator start operation directly to an exact live terminal.

    Used only when WorkRecords is proved genuinely absent (never when WorkRecords is ambiguous or unreadable).
    Validates op/project/objective/worktree/branch/run/terminal/incarnation/current provider and isolates
    malformed operation links to the seat they name.
    """
    from ce_admin_fam_pod import STARTS
    from ce_work.status import _record_binding

    if not isinstance(item, dict) or not isinstance(term, dict) or not isinstance(operations, list):
        return None
    id_counts = {}
    for op in operations:
        if isinstance(op, dict):
            oid = op.get('id')
            if isinstance(oid, str) and oid:
                id_counts[oid] = id_counts.get(oid, 0) + 1
    matches = []
    for op in operations:
        if not isinstance(op, dict):
            continue
        try:
            ident = op.get('id')
            if (not isinstance(ident, str) or not st.OP_ID.fullmatch(ident)
                    or op.get('state') != 'succeeded' or op.get('capability') not in STARTS
                    or op.get('cancel') or op.get('dropped') not in (None, False)):
                continue
            pod = op.get('pod')
            if not isinstance(pod, dict) or pod.get('project') != item['project']:
                continue
            links = pod.get('links')
            pod_link = links.get('pod') if isinstance(links, dict) else None
            links_valid = (
                isinstance(links, dict)
                and isinstance(links.get('terminal'), dict)
                and isinstance(links.get('run'), dict)
                and isinstance(pod_link, dict)
                and isinstance(pod_link.get('pod'), dict)
            )
            if not links_valid:
                if pod.get('objective') == item['objective'] or pod.get('worktree') == item['worktree']:
                    return None
                continue
            if _validate_start_pod_links(op, pod, item, require_pod_objective=False) is None:
                continue
            proof = _record_binding({'start_operation': ident}, {ident: op})
            raw_coord = pod.get('coordinator')
            if raw_coord is not None and not isinstance(raw_coord, str):
                continue
            raw_agent = proof.get('agent')
            if raw_agent is not None and not isinstance(raw_agent, str):
                continue
            agent = ce_agents.normalize(raw_agent or raw_coord)
            pod_coord = ce_agents.normalize(raw_coord) if raw_coord is not None else None
            if (not all(isinstance(item.get(k), str) and item[k] and proof.get(k) == item[k]
                        for k in ('worktree', 'run', 'branch'))
                    or proof.get('host') != 'local'
                    or not isinstance(proof.get('terminal'), str) or not pod_reads._text(proof['terminal'], 256)
                    or proof['terminal'] != term.get('handle')
                    or not isinstance(proof.get('incarnation'), str) or not pod_reads._text(proof['incarnation'], 256)
                    or proof['incarnation'] != term.get('incarnationId')
                    or agent not in ce_agents.AGENTS or pod_coord not in (None, agent)
                    or not _same_supported_agent(agent, term.get('agentIdentity'))):
                continue
            if id_counts.get(ident) != 1:
                return None
            matches.append(dict(item, terminal=proof['terminal'], incarnation=proof['incarnation'],
                                agent=agent, start_operation=ident))
        except (AttributeError, TypeError, ValueError, KeyError):
            continue
    return matches[0] if len(matches) == 1 else None


def _adopted_coordinator_route(term, *, objective):
    """Return the verified route from an owner-private `.coordinator-adopted` marker for this boot/incarnation."""
    from ce_coordinator_launch import (
        HANDLE, Refused as LaunchRefused, boot_id, coordinator_adopted_path,
        coordinator_terminal_binding, direct_worktree,
    )
    from ce_roles_thin import RecordError, read_status_file

    try:
        binding = coordinator_terminal_binding(term)
        direct_worktree(binding['worktreePath'])
        if not HANDLE.fullmatch(binding['handle']):
            return None
        path = coordinator_adopted_path(binding['worktreePath'], binding['handle'])
        os.lstat(path)
        record = read_status_file(path)
    except (OSError, ValueError, KeyError, TypeError, LaunchRefused, RecordError):
        return None
    if (not isinstance(record, dict)
            or record.get('boot_id') != boot_id()
            or record.get('worktree') != binding['worktreePath']
            or record.get('handle') != binding['handle']
            or record.get('incarnationId') != binding['incarnationId']):
        return None
    if record.get('objective') != objective:
        return None
    raw_route = record.get('route')
    typed = _typed_route(raw_route)
    if (typed and isinstance(raw_route, dict) and typed['model'] == raw_route.get('model')
            and _same_supported_agent(typed['agent'], term.get('agentIdentity'))):
        return typed
    return None


def _direct_coordinator_route(data, term, *, objective=None):
    """Return the direct launch route, or the adoption route for an already-bound objective."""
    from ce_coordinator_launch import coordinator_workspace, read_coordinator_launch

    tree, placement = coordinator_workspace(term, data.get('orca'))
    if placement is None or tree is None or tree.get('unverifiableTerminalCount') not in (None, 0):
        return None, None
    record = read_coordinator_launch(term, placement)
    if record is not None:
        raw_route = record.get('route')
        typed = _typed_route(raw_route)
        if (typed and isinstance(raw_route, dict) and typed['model'] == raw_route.get('model')
                and _same_supported_agent(typed['agent'], term.get('agentIdentity'))):
            return typed, tree
        return None, None
    if isinstance(objective, str) and objective.strip():
        adopted = _adopted_coordinator_route(term, objective=objective)
        if adopted is not None:
            return adopted, tree
    return None, None


def _direct_coordinator_title(tree, registered):
    from ce_coordinator_launch import direct_worktree

    path = tree['path']
    try:
        project, task = direct_worktree(path)
    except ValueError:
        return ''
    if (project not in registered or tree.get('repo') != project
            or path != str(c.WORKTREES / project / task)):
        return ''
    name = tree.get('displayName')
    return _utf8_line(name, 160) if _is_valid_utf8(name) else ''


def classify_pod(read, row, item, task, observation, work_status, *, previous_quiet=None):
    """Classify an exact listed row and its fresh Sources.observe_pod reading without writing any state.

    The caller verifies list uniqueness and any recorded start before observing. Pass a fresh protected report
    lookup and Sources for reproof. Returns (observation with state and report, quiet proof or None). A prior
    proof supplies digest, first_at and last_at. Only a currently proved idle or ended pane returns a proof,
    and qualified becomes true once the same evidence has spanned ten minutes.
    """
    from ce_hermes_broker import Refusal as ObserveRefusal
    from ce_peer import Refusal as PeerRefusal

    seen = dict(status._dict(observation))
    holder = seen.get('holder')
    if holder:
        public_item = _pod_item(row)
        seen['report'] = work_status(item['id'], holder=holder,
                                     **{k: v for k, v in public_item.items() if k != 'id'})
    kind = seen.get('state')
    if kind in ('working', 'closed', 'explained'):
        return seen, None
    seen['state'] = 'unknown'
    at = seen.get('at')
    if (not holder or kind not in ('idle', 'ended') or (kind == 'ended' and not item.get('start_operation'))
            or not seen.get('quiet') or not status._dated(at)):
        return seen, None
    prior = status._dict(previous_quiet)
    if any(status._dated(prior.get(key)) and at < prior[key] for key in ('first_at', 'last_at')):
        return seen, None

    report = seen.get('report') or {}
    reason = {'idle': 'reason', 'blocked': 'blocker', 'needs-you': 'reason'}.get(report.get('state'))
    try:
        if seen.get('report') is None:
            explained = None
        elif reason:
            explained = True if report.get(reason) else None
        elif task and task.get('state') in ('blocked', 'needs-you'):
            explained = True
        elif task and task.get('state') not in ('working', 'in-review'):
            explained = None
        else:
            explained = read.explained(item, holder, at)
    except (OSError, ValueError, TypeError, KeyError, st.StoreError, Refused, ObserveRefusal, PeerRefusal):
        explained = None
    if explained is True:
        seen['state'] = 'explained'
    if explained is not False:
        return seen, None

    pane, runtime, generation = holder
    tab, leaf = pane.get('tabId'), pane.get('leafId')
    digest = st.digest([[row.run, row.worktree, row.branch, row.opened], item.get('start_operation'), runtime,
                        generation, pane['handle'], pane['incarnationId'], tab, leaf, seen['quiet']])
    since = prior.get('first_at')
    if prior.get('digest') != digest or not status._dated(since):
        since = at
    seen['state'] = kind
    binding = dict(item, terminal=pane['handle'], incarnation=pane['incarnationId'],
                   agent=item.get('agent') or pane.get('agentIdentity'))
    return seen, {'item': binding, 'opened': row.opened, 'kind': kind, 'digest': digest,
                  'first_at': since, 'last_at': at, 'qualified': at - since >= status.QUIET_SECONDS,
                  'orca_runtime': runtime, 'consumer_generation': generation, 'tab': tab, 'leaf': leaf}


def _pod_observations(read, data, pod, tasks, work_status, previous, now, gaps, *,
                      is_halted=None, on_cleanup_unknown=None):
    """Rotate through exact open objectives, preserving dated quiet proof across unknown reads."""
    from ce_admin_fam_pod import bounded_observations
    from ce_hermes_broker import ReadCleanupUnknown, Refusal as ObserveRefusal
    from ce_peer import Refusal as PeerRefusal
    from ce_pod_reads import Problem, key, match

    observe = getattr(read, 'observe_pod', None)
    if not observe:
        return {}, {}, set()
    if is_halted and is_halted():
        if status.PANE_GAP not in gaps:
            gaps.append(status.PANE_GAP)
        return {}, status._dict(status._dict(previous).get('pane_checks')), set()
    rejected = set()
    saved = status._dict(status._dict(previous).get('pane_checks'))
    checks, result, candidates = {}, {}, {}
    for ident, old in saved.items():
        old = status._dict(old)
        try:
            current = match(pod, repository=old['repository'], objective=old['objective']) if pod is not None else None
        except (Problem, KeyError):
            checks[ident] = old
            continue
        if pod is None or current and [current.run, current.worktree, current.branch, current.opened] == old.get('pod'):
            checks[ident] = old

    bad = False
    for row in pod or ():
        if row.problem or not row.run:
            continue
        item = _pod_item(row)
        if not item or not _unique_pod(pod, row, item):
            bad = True
            continue
        ident = item['id']
        if not row.branch:
            rejected.add(ident)
            bad = True
            continue
        item.update(branch=row.branch)
        binding = (key(row.repository), row.worktree, row.run, row.objective)
        same_place = [ref for ref in tasks if ref[1] == row.worktree or ref[2] == row.run
                      or (ref[0] == binding[0] and ref[3] == row.objective)]
        task = tasks.get(binding)
        if same_place and (same_place != [binding] or not task):
            rejected.add(ident)
            bad = True
            continue
        if task and (task.get('start_operation') is not None or task.get('terminal') is not None):
            item = _managed_start(item, task, _list(data.get('operations')))
            if not item:
                rejected.add(ident)
                bad = True
                continue
        candidates[ident] = item, row, task

    def attempt(ident):
        stamp = status._dict(checks.get(ident)).get('checked')
        return stamp if status._dated(stamp) and stamp <= now else 0

    batch = sorted(candidates, key=lambda ident: (attempt(ident), ident))[:status.PANE_BATCH]
    deadline = time.monotonic() + status.PANE_BUDGET
    errors = (OSError, ValueError, TypeError, KeyError, st.StoreError, Refused, ObserveRefusal, PeerRefusal)

    def read_one(ident):
        if is_halted and is_halted():
            return {}
        item, _, _ = candidates[ident]
        try:
            return status._dict(observe(item, status._dict(data.get('orca')), deadline - 1))
        except ReadCleanupUnknown as error:
            if on_cleanup_unknown is not None:
                on_cleanup_unknown(error)
            return {}
        except Exception:
            return {}

    try:
        observations = bounded_observations(batch, read_one, deadline=deadline, parallelism=status.PANE_BATCH)
    except ReadCleanupUnknown as error:
        if on_cleanup_unknown is not None:
            on_cleanup_unknown(error)
        observations = [{} for _ in batch]
    except errors:
        observations = [{} for _ in batch]
    if is_halted and is_halted() and on_cleanup_unknown is not None:
        on_cleanup_unknown(None)
    for ident, observation in zip(batch, observations):
        item, row, task = candidates[ident]
        old = checks.get(ident) or {}
        cache = dict(old, checked=now, repository=c.OWNER + '/' + item['project'], objective=row.objective,
                     pod=[row.run, row.worktree, row.branch, row.opened])
        old_quiet = status._dict(cache.get('quiet'))
        prior = {'digest': old_quiet.get('proof'), 'first_at': old_quiet.get('since'), 'last_at': old_quiet.get('last')}
        seen, proof = classify_pod(read, row, item, task, observation, work_status, previous_quiet=prior)
        result[ident] = seen
        if seen.get('state') in ('working', 'closed', 'explained'):
            cache.pop('quiet', None)
        elif proof is not None:
            cache['quiet'] = {'proof': proof['digest'], 'since': proof['first_at'], 'last': proof['last_at']}
            if proof['qualified']:
                seen['silent_short'] = status.short_time(proof['first_at'], proof['last_at'])
                if (proof['kind'] == 'idle' and seen['holder'][0]['connected'] is True
                        or proof['kind'] == 'ended' and item.get('start_operation')):
                    seen['silent_proof'] = proof
        checks[ident] = cache
    if bad or len(batch) < len(candidates) or any(
            row.get('state') in (None, 'unknown') or row.get('state') in ('idle', 'ended') and not row.get('quiet')
            for row in result.values()):
        gaps.append(status.PANE_GAP)
    return result, checks, rejected


def _report_text(report):
    from ce_shared_fmt import STATUS_REPORT_TEXT_FIELDS

    return {key: text for key in STATUS_REPORT_TEXT_FIELDS if (text := line(_text(report.get(key)), 240))}


def _report_facts(report, now):
    if not report:
        return {}
    from ce_work.status import _timestamp

    at = _timestamp(report.get('updated_at'))
    changed = status.short_time(at, now)
    blocked = report.get('state') == 'blocked'
    fields = _report_text(report)
    return {'report_state': line(report.get('state'), 30), 'report_short': changed,
            **({'report_at': at} if at is not None else {}),
            'report_reason': fields.get('reason', ''),
            **{'report_' + key: value for key, value in fields.items() if key != 'reason'},
            'work_blocker': line(report.get('blocker')) if blocked else '',
            'unblocker': line(report.get('next_step')) if blocked else ''}


def _pod_work_row(row, task, work_status, now, *, holder=None, item, proved, report=None):
    placement = _pod_placement(row, task)
    if task:
        from ce_work.status import _timestamp
        placement.update(work_state=task.get('state'), work_at=_timestamp(task.get('updated_at')) or 0,
                         work_changed_short=status.short_time(task.get('updated_at'), now))
    if item and row.run:
        allow_idle = not row.unaccepted and (not task or task.get('state') not in ('working', 'in-review', 'blocked', 'needs-you'))
        if report is None:
            report = work_status(item['id'], holder=holder, allow_idle=allow_idle,
                                 **{k: v for k, v in item.items() if k != 'id'}) or {}
        placement.update(_report_facts(report, now))
        if report.get('state') == 'blocked' and proved.get(item['id']) is report:
            placement['pod_hold'] = True
        if report.get('state') == 'idle' and allow_idle and (not holder or holder[0]['connected']):
            if reason := line(report.get('reason'), 240):
                placement.update(repo=item['project'], idle_reason=reason, next=reason)
        elif (report.get('state') in ('blocked', 'needs-you', 'in-review') and report.get('next_step')
                and (report.get('state') == 'blocked' or not task or task.get('state') in ('working', report['state']))):
            placement['next'] = line(report['next_step'])
    return placement


def _recovery_row(read, gaps):
    try:
        recovery = read('recovery')
        if not isinstance(recovery, list) or any(not isinstance(item, str) for item in recovery):
            raise ValueError('Unknown recovery source shape')
        if not recovery:
            return None, ''
    except (OSError, ValueError, KeyError, TypeError, st.StoreError):
        recovery = None
        gaps.append(RECOVERY_GAP)
    return ({'id': 'orca-recovery', 'lane': 'paused', 'repo': 'os', 'number': None,
             'title': 'Orca session recovery', 'url': '', 'who': 'Director',
             'next': ('Director checks the recorded recovery and follows each held session’s next step.' if recovery
                      else 'Director checks the unreadable recovery records.')},
            'Orca recovery records ' + ', '.join(recovery or ()))


def _empty_queue_row(read, now):
    """Render Watch's proved empty-queue episode state on the Workboard (`nothing left to start` when proved)."""
    from ce_release_waits import STALE_REPORT_AGE

    try:
        report = read('empty_queue')
    except (KeyError, OSError, ValueError, TypeError, st.StoreError):
        return None
    if not isinstance(report, dict) or report.get('state') != 'empty' or report.get('episode_open') is not True:
        return None
    observed_at = report.get('observed_at')
    if type(observed_at) not in (int, float) or not 0 <= now - observed_at <= STALE_REPORT_AGE:
        return None
    if report.get('nothing_left') is True:
        next_text = 'nothing left to start'
    else:
        parts = []
        unfiled = report.get('unfiled') if isinstance(report.get('unfiled'), dict) else {}
        unready = report.get('unready') if isinstance(report.get('unready'), dict) else {}
        if unfiled.get('status') == 'unknown':
            parts.append('Unfiled: unknown')
        elif unfiled.get('items'):
            parts.append(f"Unfiled: {len(unfiled['items'])} plan(s)")
        if unready.get('status') == 'unknown':
            parts.append('Unready: unknown')
        elif unready.get('items'):
            parts.append(f"Unready: {len(unready['items'])} issue(s)")
        next_text = '; '.join(parts) if parts else 'Free slots with empty ready queue'
    return {
        'id': 'watch-empty-queue',
        'lane': 'paused',
        'repo': 'os',
        'number': None,
        'url': '',
        'title': 'Free slots, empty queue',
        'who': 'Repository lead',
        'next': next_text,
        'empty_queue_state': 'empty',
        'nothing_left': bool(report.get('nothing_left')),
    }


def _weekly_delivery_view(read, now):
    """Build the Workboard's weekly delivery counters view from durable Watch and start-ready stores."""
    import ce_delivery_admission as admission

    return admission.weekly_view_from_reader(read, now)


def _stale_wait_rows(read, now):
    """Render Watch's stale wait report as one Workboard row per objective."""
    from ce_release_waits import read_stale_entries, stale_entry_detail

    try:
        report = read('stale_waits')
    except (KeyError, OSError, ValueError, TypeError, st.StoreError):
        return []
    return [{
        'id': 'watch-stale-wait:' + st.digest([item['repository'], item['objective']])[7:39],
        'lane': 'paused', 'repo': _repo(item['repository']), 'number': None, 'url': '',
        'title': ('Overlapping work' if 'overlap' in item['reasons'] else
                  'Install dependency' if 'install_blocker' in item['reasons'] else
                  'Unready work' if 'unready' in item['reasons'] else f"Stale waits · {item['objective']}"),
        'who': 'Repository lead', 'next': stale_entry_detail(item),
        **({'wait_objective': item['objective'], 'wait_since': item['since']}
           if 'idle' in item['reasons'] else {}),
    } for item in read_stale_entries(report, now)]


def _late_ci_wake_rows(read, now):
    """Render Watch's late completed CI wakes (>15m delay) as Workboard rows."""
    try:
        report = read('late_ci_wakes')
    except (KeyError, OSError, ValueError, TypeError, st.StoreError):
        return []
    if not isinstance(report, dict):
        return []
    items = report.get('items')
    if not isinstance(items, list):
        return []
    rows = []
    for item in items:
        if not isinstance(item, dict):
            continue
        ci_run = item.get('ci_run')
        repository = item.get('repository')
        waiting_run = item.get('run')
        observed_at = item.get('observed_at')
        delay_s = item.get('delay_s')
        if (not isinstance(ci_run, str) or not ci_run
                or not isinstance(repository, str) or not repository
                or not isinstance(waiting_run, str) or not waiting_run
                or type(observed_at) not in (int, float)
                or type(delay_s) not in (int, float)):
            continue
        if not 0 <= now - observed_at <= 3600:
            continue
        project = item.get('project')
        repo_name = project if isinstance(project, str) and project else _repo(repository)
        delay_min = max(15, int(delay_s // 60))
        att = item.get('attempt', 1)
        if item.get('reason') == 'delivery_delay':
            next_text = f'CI run {ci_run} delivery to {waiting_run} was delayed by {delay_min}m'
        else:
            next_text = f'CI run {ci_run} completed {delay_min}m before Watch observed it for {waiting_run}'
        rows.append({
            'id': 'watch-late-ci-wake:' + st.digest([repository, ci_run, waiting_run, str(att)])[7:39],
            'lane': 'paused',
            'repo': repo_name,
            'number': None,
            'url': '',
            'title': f'Late CI wake · run {ci_run}',
            'who': f'{repo_name} lead',
            'next': next_text,
        })
    return rows


FOLLOW_UP_ROW_PREFIX = 'owed-follow-up:'


def _owed_follow_up_rows(admin, now, gaps, last_threads):
    from ce_telegram_results import FOLLOW_UP_READ_GAP, ResultStore

    root = getattr(getattr(admin, 'store', None), 'root', None)
    if root is None:
        return []
    try:
        overdue = ResultStore(Path(root) / 'telegram-results').overdue_follow_ups(now)
        threads = sorted(overdue.values())
    except (OSError, ValueError, st.StoreError):
        gaps.append(FOLLOW_UP_READ_GAP)
        threads = last_threads
    return [{
        'id': FOLLOW_UP_ROW_PREFIX + str(thread), 'lane': 'paused', 'repo': 'os', 'number': None, 'url': '',
        'title': 'Director follow-up overdue', 'who': 'Director',
        'next': f'Send the follow-up to Telegram message {thread}',
    } for thread in threads]


# ---------- the projection: one status reading becomes work, release and agent rows ----------

def _event(source, kind, value, state=None):
    from ce_work.status import _timestamp

    date = status._record_time(value) if isinstance(value, str) else None
    try:
        at = date.timestamp() if date is not None else _timestamp(value) if not isinstance(value, str) else None
        if at is not None:
            return {'source': source, 'kind': kind, 'at': _iso(at, timespec='auto'), 'state': state}
    except (ValueError, OverflowError, OSError):
        pass
    return None


def _timeline_entry(events, *, earlier=True, binding=False, assignments=None):
    facts = {(e['source'], e['kind'], e['at'], e['state']): e for e in events if e is not None}
    ordered = sorted(facts.values(), key=lambda e: _seconds(e['at']))
    if len(ordered) <= TIMELINE_EVENTS:
        kept = ordered
    else:
        pinned = []
        seen_opened = set()
        for ev in ordered:
            if ev['kind'] == 'opened' and ev['source'] in ('github', 'pod') and ev['source'] not in seen_opened:
                seen_opened.add(ev['source'])
                pinned.append(ev)
        for ev in reversed(ordered):
            if ev['kind'] in ('closed', 'settled', 'done', 'dropped') and ev not in pinned:
                pinned.append(ev)
                if len(pinned) >= 4:
                    break
        pinned_ids = {id(ev) for ev in pinned}
        rest = [ev for ev in ordered if id(ev) not in pinned_ids]
        room = max(0, TIMELINE_EVENTS - len(pinned))
        kept = sorted(pinned + (rest[-room:] if room else []), key=lambda e: _seconds(e['at']))
    entry = {'events': kept, 'earlier_unavailable': earlier,
             'binding_unavailable': binding, 'omitted_events': max(0, len(ordered) - len(kept))}
    if assignments:
        sort_key = lambda a: (_seconds(a.get('dispatched_at')) or _seconds(a.get('accepted_at')) or 0,
                              a.get('assignment', ''))
        ordered_assignments = sorted(assignments, key=sort_key)
        if len(ordered_assignments) <= TIMELINE_ASSIGNMENTS:
            kept_assignments = ordered_assignments
        else:
            active_items = [a for a in ordered_assignments if a.get('active') is True][-TIMELINE_ASSIGNMENTS:]
            active_ids = {id(a) for a in active_items}
            settled_items = [a for a in ordered_assignments if id(a) not in active_ids]
            room = max(0, TIMELINE_ASSIGNMENTS - len(active_items))
            kept_assignments = sorted(active_items + (settled_items[-room:] if room else []), key=sort_key)
        entry['assignments'] = kept_assignments
        omitted_assignments = max(0, len(ordered_assignments) - len(kept_assignments))
        if omitted_assignments:
            entry['omitted_assignments'] = omitted_assignments
    return entry


def _operation_events(op, *, settlement=None):
    for entry in _list(op.get('history')):
        if isinstance(entry, dict) and entry.get('state') in st.STATES:
            settled = settlement is not None and entry['state'] == op['state'] and _seconds(entry.get('at')) == settlement
            yield _event('operation', 'settled' if settled else 'transition', entry.get('at'), entry['state'])


def _report_events(read, item, report):
    from ce_shared_fmt import AGENT_STATES

    try:
        source = getattr(read, 'status_history', None)
        entries = _list(status._dict(source(item) if source else None).get('events'))
    except (OSError, ValueError, KeyError, st.StoreError, Refused):
        entries = []
    events = []
    for entry in entries:
        if (not isinstance(entry, dict) or entry.get('state') not in AGENT_STATES
                or type(entry.get('initial')) is not bool):
            continue
        kind = 'observation' if entry['initial'] else 'transition'
        if event := _event('report', kind, entry.get('updated_at'), entry['state']):
            events.append(dict(event, **_report_text(entry)))
    if report and (last := _event('report', 'observation', report.get('updated_at'), report.get('state'))):
        for event in events:
            if (event['at'], event['state']) == (last['at'], last['state']):
                for key, value in _report_text(report).items():
                    event.setdefault(key, value)
                break
        else:
            events.append(dict(last, **_report_text(report)))
    return events


def _pod_assignment_chronology(row, repository, now):
    """Extract verifiable dated Pod merge markers and assignment chronology from one exact batch row.

    Pod 0.23.34 exposes `dispatched` and `accepted` (not separate worker start/finish timestamps).
    Fails closed when chronology is unavailable, invalid, predates opening, or is future-dated.
    """
    if row is None or not isinstance(repository, str) or not status._dated(now):
        return [], []
    chron = pod_reads.batch_objective_chronology(row, repository)
    if not chron.ok:
        return [], []
    opened_ts = _seconds(row.opened)
    for ts in chron.merged_at:
        if ts > now or (opened_ts is not None and ts < opened_ts):
            return [], []
    for rec in chron.assignments:
        for ts in (rec.dispatched_at, rec.accepted_at):
            if ts is not None and (ts > now or (opened_ts is not None and ts < opened_ts)):
                return [], []
    merged_events = [_event('pod', 'settled', ts) for ts in chron.merged_at]
    assignment_items = [
        {
            'assignment': rec.assignment,
            'role': rec.role,
            'state': _TIMELINE_ASSIGNMENT_ROLES[rec.role],
            'dispatched_at': _iso(rec.dispatched_at, timespec='auto') if rec.dispatched_at is not None else None,
            'accepted_at': _iso(rec.accepted_at, timespec='auto') if rec.accepted_at is not None else None,
            'active': rec.active,
            **({'decision': rec.decision, 'outcome': rec.outcome} if rec.accepted_at is not None else {}),
            **({'review_route': status._sanitize_pod_route(review['route'])}
               if (review := chron.reviews.get(rec.assignment, {})).get('route') else {}),
            **({'verdict': review['verdict'], 'verdict_at': _iso(review['verdict_at'], timespec='auto')}
               if review.get('verdict') and review['verdict_at'] <= now else {}),
        }
        for rec in chron.assignments
    ]
    return merged_events, assignment_items


def _orca_timeline_event(item, seen, orca, now, *, opened_ts=None, report=None, task=None):
    """Extract a genuinely dated Orca coordinator state start when verified across the exact connected holder."""
    holder = seen.get('holder')
    if not holder or not isinstance(orca, dict) or not status._dated(now):
        return None
    pane, holder_runtime = holder[0], holder[1]
    if not isinstance(pane, dict) or pane.get('connected') is not True:
        return None
    complete, runtime, locations, _ = _complete_local_orca({'orca': orca})
    if not complete or holder_runtime != runtime:
        return None
    tree = locations.get(item['worktree'])
    if not tree or type(tree.get('unverifiableTerminalCount')) is not int or tree['unverifiableTerminalCount'] != 0:
        return None
    activity = status._activity(orca, item, holder)
    if (not activity or sum(isinstance(other, dict) and other.get('paneKey') == activity['paneKey']
                            for other in _list(tree.get('agents'))) != 1):
        return None
    seen_state, act_state = seen.get('state'), activity.get('state')
    if seen_state == 'working' and act_state == 'working':
        state = 'working'
    elif (seen_state == 'explained' and act_state == 'waiting'
          and isinstance(activity.get('waitingOn'), str)
          and activity['waitingOn'].strip().lower() not in ('', 'unknown', 'none')):
        state = 'waiting'
    elif (act_state == 'idle'
          and (seen_state == 'idle'
               or (seen_state == 'explained'
                   and not (report and report.get('state') in ('blocked', 'needs-you'))
                   and not (task and task.get('state') in ('blocked', 'needs-you'))))):
        state = 'idle'
    else:
        return None
    started = activity.get('stateStartedAt')
    if not _bounded_dated(started, upper=now * 1000) or started < 10**12:
        return None
    started_sec = started / 1000
    if opened_ts is not None and started_sec < opened_ts:
        return None
    return _event('orca', 'transition', started_sec, state)


def _pod_timeline(read, item, task, seen, proved, operations, *, row=None, repository=None,
                  orca=None, now=None, assignments=None):
    from ce_shared_fmt import WORK_STATES as STATES

    managed = _managed_start(item, task, operations) if task and task.get('start_operation') else None
    events = []
    if managed:
        start = next(op for op in operations if op.get('id') == managed['start_operation'])
        events.extend(_operation_events(start))
    if row is not None and repository is not None and now is not None:
        merged_events, assignment_items = _pod_assignment_chronology(row, repository, now)
        events.extend(merged_events)
        if assignments is not None and assignment_items:
            assignments.extend(assignment_items)
    report = proved.get(item['id'])
    binding = report['item'] if report else None
    if holder := seen.get('holder'):
        pane = holder[0]
        # A current observation can identify history even if the last report aged out of the store.
        binding = (dict({k: v for k, v in item.items() if k != 'branch'}, terminal=pane['handle'],
                        incarnation=pane['incarnationId']) if pane['connected'] else None)
        if report and report['item'] != binding:
            report = None
    if binding:
        events.extend(_report_events(read, binding, report))
        if orca is not None and now is not None:
            opened_ts = _seconds(row.opened) if row is not None else None
            if orca_ev := _orca_timeline_event(item, seen, orca, now, opened_ts=opened_ts,
                                               report=report, task=task):
                events.append(orca_ev)
        if (task and task.get('state') in STATES and task.get('terminal') in (None, binding['terminal'])
                and (not task.get('start_operation') or managed and
                     all(managed[k] == binding[k] for k in ('terminal', 'incarnation')))):
            events.append(_event('work-record', 'observation', task.get('updated_at'), task['state']))
    return events, binding is None


def _timeline(work, entries):
    ordered = [(row['id'], entries[row['id']]) for row in work if row['id'] in entries]
    kept, omitted = ordered[:TIMELINE_ROWS], ordered[TIMELINE_ROWS:]
    return {'work': dict(kept), 'work_unavailable': False, 'omitted_rows': len(omitted),
            'omitted_events': sum(len(row['events']) + row['omitted_events'] for _, row in omitted)}


_OWNER_REQUESTS_UNSET = object()


def _unavailable_pod_waits():
    return {'status': 'unavailable', 'items': [], 'omitted': 0}


def _read_pod_wait_warnings(read, now):
    """Read live failed-retry warnings for owner waits from owner-request records, failing safe."""
    if read is None or not hasattr(read, 'admin'):
        return None
    try:
        from ce_owner_requests import IDENT, card_retry_failed
        store = getattr(read.admin, 'store', None)
        if store is None or store.foreign():
            return None
        control = st.read_json(store.state_path)
        epoch, mode = status._dict(control).get('epoch'), status._dict(control).get('mode')
        if type(epoch) is not int or epoch < 1 or mode not in st.MODES:
            return None
        if mode == 'stopped':
            return {}
        rows = read.page_owner_requests
        if not isinstance(rows, list):
            return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError, st.StoreError):
        return None
    warnings = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        ident = row.get('id')
        if isinstance(ident, str) and IDENT.fullmatch(ident) and card_retry_failed(row, now, epoch=epoch):
            warnings[ident] = 'card not delivered'
    return warnings


def _doubtful_waits(pod):
    """The objectives whose own waits Pod cannot tell apart: one name open in several repositories (#1304)."""
    rows = pod if isinstance(pod, list) else ()
    return sorted({row.objective for row in rows
                   if isinstance(row, pod_reads.Row) and row.problem is None and row.waits is None})


def _pod_waits(pod, resolve, *, owner_requests=None, owner_warnings=None):
    """Project validated Pod waits from the single existing Pod inventory read, failing closed.

    An objective whose own waits are in doubt hides no other one's; with nothing else to show, the list is unavailable."""
    from ce_owner_requests import IDENT as OWNER_IDENT, owner_requests_by_id, owner_wait_answer_state

    if not isinstance(pod, list) or any(not isinstance(row, pod_reads.Row) for row in pod):
        return _unavailable_pod_waits()
    if any(row.problem is not None for row in pod):
        return _unavailable_pod_waits()
    by_id = owner_requests_by_id(owner_requests)
    items, seen = [], set()
    for row in pod:
        if row.waits is None:
            continue
        if not isinstance(row.waits, (tuple, list)) or len(row.waits) > pod_reads.ROWS:
            return _unavailable_pod_waits()
        if not row.waits:
            continue
        repository = resolve(row.repository)
        repo = _repo(repository or row.repository)
        for wait in row.waits:
            if (not isinstance(wait, pod_reads.Wait)
                    or wait.objective != row.objective
                    or not pod_reads.NAME.fullmatch(wait.objective)
                    or wait.type not in pod_reads.WAIT_TYPES
                    or not pod_reads._wait_value(wait.value)
                    or not pod_reads._bounded_epoch(wait.at)):
                return _unavailable_pod_waits()
            ident = (row.repository, wait.objective, wait.type, wait.value)
            if ident in seen:
                return _unavailable_pod_waits()
            seen.add(ident)
            item = {
                'objective': wait.objective,
                'repository': _valid_utf8_text(repo)[:120],
                'type': wait.type,
                'value': wait.value,
                'at': wait.at,
            }
            if wait.type == 'owner' and OWNER_IDENT.fullmatch(wait.value):
                item['owner_answer'] = owner_wait_answer_state(wait.value, by_id)
            if wait.type == 'owner' and isinstance(owner_warnings, dict):
                warning = owner_warnings.get(wait.value)
                if warning in POD_WAIT_WARNINGS:
                    item['warning'] = warning
            items.append(item)
            if len(items) > pod_reads.ROWS:
                return _unavailable_pod_waits()
    if not items and _doubtful_waits(pod):
        return _unavailable_pod_waits()
    items.sort(key=lambda item: (item['at'], item['objective'], item['repository'], item['type'], item['value']))
    return {'status': 'ok', 'items': items, 'omitted': 0}


def _view_pod_waits(raw, *, stale=False, owner_requests=_OWNER_REQUESTS_UNSET,
                    live_owner_warnings=None, drop_unverified_warnings=False):
    """Validate cached Pod waits for a page read; stale, absent, or malformed data fails closed."""
    from ce_owner_requests import (
        IDENT as OWNER_IDENT,
        OWNER_WAIT_ANSWER_STATES,
        owner_requests_by_id,
        owner_wait_answer_state,
    )

    if stale or not isinstance(raw, dict) or raw.get('status') != 'ok':
        return _unavailable_pod_waits()
    raw_items = raw.get('items')
    omitted = raw.get('omitted', 0)
    if (not isinstance(raw_items, list) or len(raw_items) > pod_reads.ROWS
            or type(omitted) is not int or omitted != 0):
        return _unavailable_pod_waits()
    refresh_owner = owner_requests is not _OWNER_REQUESTS_UNSET
    by_id = owner_requests_by_id(owner_requests) if refresh_owner else None
    items, seen = [], set()
    for entry in raw_items:
        if not isinstance(entry, dict):
            return _unavailable_pod_waits()
        keys = set(entry)
        if not ({'objective', 'type', 'value', 'at'} <= keys <= {'objective', 'type', 'value', 'at', 'repository', 'owner_answer', 'warning'}):
            return _unavailable_pod_waits()
        objective, wait_type, value, at = entry['objective'], entry['type'], entry['value'], entry['at']
        repo = entry.get('repository', '')
        has_warning = 'warning' in entry
        warning = entry.get('warning') if has_warning else None
        if (not isinstance(objective, str) or not pod_reads.NAME.fullmatch(objective)
                or not isinstance(wait_type, str) or wait_type not in pod_reads.WAIT_TYPES
                or not pod_reads._wait_value(value)
                or not pod_reads._bounded_epoch(at)
                or not isinstance(repo, str) or len(repo) > 120 or not _is_valid_utf8(repo)
                or any(ord(ch) < 32 for ch in repo)
                or (has_warning and (wait_type != 'owner' or not isinstance(warning, str)
                                     or warning not in POD_WAIT_WARNINGS))):
            return _unavailable_pod_waits()
        is_owner_card = wait_type == 'owner' and OWNER_IDENT.fullmatch(value) is not None
        if 'owner_answer' in entry:
            raw_answer = entry['owner_answer']
            if not is_owner_card or not isinstance(raw_answer, str) or raw_answer not in OWNER_WAIT_ANSWER_STATES:
                return _unavailable_pod_waits()
        ident = (repo, objective, wait_type, value)
        if ident in seen:
            return _unavailable_pod_waits()
        seen.add(ident)
        if wait_type == 'owner':
            if isinstance(live_owner_warnings, dict):
                live_warning = live_owner_warnings.get(value)
                warning = live_warning if live_warning in POD_WAIT_WARNINGS else None
            elif drop_unverified_warnings:
                warning = None
        item = {
            'objective': objective,
            'repository': repo,
            'type': wait_type,
            'value': value,
            'at': at,
        }
        if is_owner_card:
            if refresh_owner:
                item['owner_answer'] = owner_wait_answer_state(value, by_id)
            elif 'owner_answer' in entry:
                item['owner_answer'] = entry['owner_answer']
        if warning is not None:
            item['warning'] = warning
        items.append(item)
    return {'status': 'ok', 'items': items, 'omitted': omitted}


def project(read, data, edge, *, now, gaps=(), previous=None, silent_proofs=None):
    """Board rows from ce_work.status.generate's reading and its reading gaps. It never raises: a status refresh must
    not stop for it."""
    try:
        return _project(read, data, edge, now, list(dict.fromkeys(gaps)), previous, silent_proofs)
    except Exception as exc:
        print(f'ce-om-board: project failed ({type(exc).__name__})', file=sys.stderr, flush=True)
        return {'work': [], 'releases': [], 'agents': [], 'details': [], 'role_evidence': [], 'gaps': ['Board: unknown'],
                'incomplete': ['board', 'github', 'pod'], 'pane_checks': status._dict(previous).get('pane_checks', {}),
                'kpi_daily': _update_kpi_daily(previous, {}, now=now),
                'pod_waits': _unavailable_pod_waits()}


def _project(read, data, edge, now, gaps, previous, silent_proofs):
    from ce_admin import operation_project
    from ce_admin_callers import DIRECTOR_DUTY
    from ce_pod_reads import Row, SLUG, key
    rows, details, incomplete, folded = {}, {}, [], []
    timeline, proved, private_proofs = {}, {}, {}
    from ce_hermes_broker import ReadCleanupUnknown, Refusal as ObserveRefusal
    from ce_work.status import fixed_role_reports

    native_halted = [bool(getattr(read, '_native_halted', False))]

    def is_halted():
        return native_halted[0] or bool(getattr(read, '_native_halted', False))

    def halt_native(error=None):
        native_halted[0] = True
        if error is not None and hasattr(read, '_mark_cleanup_unknown'):
            read._mark_cleanup_unknown(error)
        elif hasattr(read, '_native_halted'):
            read._native_halted = True
        unit = getattr(error, 'unit', None) if error is not None else None
        if unit is None:
            unit = getattr(read, '_native_halt_unit', None)
        name = unit if isinstance(unit, str) and status.OBSERVE_UNIT.fullmatch(unit) else None
        msg = ('A bounded public read could not be confirmed stopped'
               + (f' ({name})' if name else '') + '; remaining agents are unknown.')
        if msg not in gaps:
            gaps.append(msg)

    if is_halted():
        halt_native(None)

    terminal_observation = None
    terminal_attempted = False
    ps_runtime = status._dict(data.get('orca')).get('runtime')
    if not is_halted() and isinstance(ps_runtime, str) and ps_runtime and getattr(read, 'agent_terminals', None):
        # A later Run or Work read may halt native observation. Sample the endpoints first and
        # charge the read to the existing Agents budget when the rest of that phase resumes.
        terminal_attempted = True
        started = time.monotonic()
        try:
            inventory = _read_agent_terminals(read, started + status.READ_SECONDS)
        except ReadCleanupUnknown as error:
            halt_native(error)
        except Exception as error:
            gaps.append('Agents facts unavailable: ' + type(error).__name__)
        else:
            if is_halted():
                halt_native(None)
            else:
                terminal_observation = inventory, time.monotonic() - started

    retained = {}
    work_status, reports_observed = _work_status(read, gaps, proved=proved, retained=retained,
                                                 is_halted=is_halted, on_cleanup_unknown=halt_native)
    holder_reader = getattr(read, 'holder', None)
    lead_idle = {}
    role_rows = _list(data.get('roles'))
    leads, lead_holders, holder_unavailable = {}, {}, set()
    holder_budget = 8
    lead_fields = ('role', 'project', 'worktree', 'run', 'terminal', 'incarnation')
    registered = getattr(getattr(read, 'admin', None), 'registered', ())
    for role in role_rows:
        if isinstance(role, dict) and role.get('role') == 'lead' and isinstance(role.get('project'), str):
            leads.setdefault(role['project'], []).append(role)

    def put(row, record, labels=''):
        rows[row['id']] = row
        details[row['id']] = {'id': row['id'], 'record': line(record, 300), **({'labels': labels} if labels else {})}

    def issue(item, lane, record, next_line='', **extra):
        repository, number = (item.get('repository') or {}).get('nameWithOwner'), item.get('number')
        ident = _repo(repository) + '#' + str(number)
        if not isinstance(repository, str) or type(number) is not int or not ROW_ID.fullmatch(ident):
            return
        labels = ', '.join(line(label.get('name'), 60) for label in _list(item.get('labels')) if isinstance(label, dict))
        put({'id': ident, 'lane': lane, 'repo': _repo(repository), 'number': number, 'title': line(item.get('title'), 160),
             'url': _url(item.get('url')), 'next': next_line, 'who': '',
             'opened_short': status.short_time(item.get('createdAt'), now),
             'changed_short': status.short_time(item.get('updatedAt'), now),
             'issue_why': status.issue_why(item.get('why')), **extra}, record, line(labels, 300))
        events = [_event('github', 'opened', item.get('createdAt'))]
        if lane == 'done':
            events.append(_event('github', 'closed', item.get('closedAt')))
        updated = _event('github', 'updated', item.get('updatedAt'))
        if updated and not any(event and event['at'] == updated['at'] for event in events):
            events.append(updated)
        timeline[ident] = _timeline_entry(events)
        return ident

    def holder_facts(holder, label, role=None):
        if not holder or not holder[0]['connected']:
            return {'holder_gap': 'Current holder and route unknown'}
        pane = holder[0]
        agent = line(pane.get('agentIdentity'), 20)
        route = (role or {}).get('effective_route') or {}
        at = (role or {}).get('route_observation')
        proved_route = (route.get('agent') == agent and route.get('model') and route.get('effort')
                        and type(at) in (int, float) and 0 <= now - at <= status.MAX_AGE)
        facts = {'holder': label, 'holder_route': ' / '.join(line(route[k], 100) for k in ('agent', 'model', 'effort'))
                 if proved_route else agent, 'route_gap': '' if proved_route else 'Model and effort unknown'}
        recorded = _typed_route(route)
        if recorded and recorded['agent'] == agent and status._dated(at) and at <= now:
            facts.update(holder_recorded_route=' / '.join(recorded[key] for key in ('agent', 'model', 'effort')),
                         holder_recorded_route_at=_iso(at))
        return facts

    def lead_holder(role, binding):
        nonlocal holder_budget
        if is_halted() or not holder_reader or not all(binding.values()) or not role.get('orca_runtime'):
            if is_halted():
                holder_unavailable.add(_role_id(role))
            return None
        item = dict(binding, orca_runtime=role['orca_runtime'], branch=role.get('branch'))
        exact = tuple(item.values())
        if exact not in lead_holders:
            if holder_budget <= 0:
                holder_unavailable.add(_role_id(role))
                return None
            started = time.monotonic()
            try:
                lead_holders[exact] = holder_reader(item, started + holder_budget)
            except ReadCleanupUnknown as error:
                halt_native(error)
                lead_holders[exact] = None
                holder_unavailable.add(_role_id(role))
            except (OSError, ValueError, TimeoutError, Refused, st.StoreError, ObserveRefusal):
                lead_holders[exact] = None
                holder_unavailable.add(_role_id(role))
                gap = 'Role holder read refused: some current holder evidence unavailable'
                if gap not in gaps:
                    gaps.append(gap)
            finally:
                # The fixed-role and later holder reads share one allowance. Unrelated Pod reads do not spend it.
                holder_budget -= time.monotonic() - started
        return lead_holders[exact]

    # Fixed roles have first use of the bounded holder reads, before Pod task and worker evidence.
    def role_holder(role):
        return lead_holder(role, {k: role.get(k) for k in lead_fields})
    native_state_since = {}
    try:
        role_evidence = _role_evidence(read, data, role_rows, [], role_holder, now, gaps,
                                       is_halted=is_halted, on_cleanup_unknown=halt_native,
                                       holder_unavailable=holder_unavailable,
                                       state_since_out=native_state_since)
    except Exception:
        role_evidence = []
        gaps.append('Role evidence: unknown')

    def settlement_actor(op):
        try:
            project = operation_project(op) if isinstance(op.get('args'), dict) else None
            candidates = leads.get(project, ())
            if project not in registered or len(candidates) != 1:
                return 'Director'
            lead, = candidates
            agent = ce_agents.normalize(status._dict(lead.get('requested_route')).get('agent'))
            if (lead.get('state') != 'running' or lead.get('pending') or lead.get('exit_proof')
                    or lead.get('host') != 'local' or not lead.get('branch') or agent not in ce_agents.AGENTS):
                return 'Director'
            holder = lead_holder(lead, {k: lead.get(k) for k in lead_fields})
            if holder and holder[0]['connected'] and ce_agents.normalize(holder[0].get('agentIdentity')) == agent:
                return _role_label(lead)
            return 'Director'
        except ReadCleanupUnknown as error:
            halt_native(error)
            return 'Director'
        except Exception:
            gap = 'Operation settlement actor: holder read unavailable'
            if gap not in gaps:
                gaps.append(gap)
            return 'Director'

    def owned_issue(item):
        repo = status._dict(item.get('repository')).get('nameWithOwner')
        return isinstance(repo, str) and bool(SLUG.fullmatch(repo)) and repo.split('/')[0].casefold() == c.OWNER.casefold()

    import ce_priority
    import ce_start_ready
    github_issues = {}
    wait_or_hold_issues = set()
    wait_or_hold_numbers = set()
    for item in _list(data.get('github')):
        if isinstance(item, dict):
            ident = issue(item, 'later', 'GitHub: an open issue no other record names')
            if ident and owned_issue(item):
                github_issues[ident] = rows[ident]
                if (_repo(item['repository']['nameWithOwner']) == 'os'
                        and ce_priority.hold_or_wait_labels(_list(item.get('labels')))):
                    wait_or_hold_issues.add(ident)
                    if type(item.get('number')) is int:
                        wait_or_hold_numbers.add(item['number'])
    try:
        closed = data['closed'] if 'closed' in data else read('closed')
        if not isinstance(closed, list):
            raise ValueError('Unknown source shape')
    except Exception:
        closed = []
        gaps.append('GitHub closed issues: unknown')
    closed_incomplete = len(closed) >= status.CLOSED_ISSUE_LIMIT or 'GitHub closed issues: unknown' in gaps
    open_issues = {ident.casefold(): ident for ident in github_issues}
    for item in closed:
        when = _seconds(item.get('closedAt')) if isinstance(item, dict) else None
        if when is None or when > now or not owned_issue(item):
            closed_incomplete = True
        elif now - when <= DONE_DAYS * 86400:
            repo = _repo(item['repository']['nameWithOwner'])
            overlap = open_issues.get((repo + '#' + str(item.get('number'))).casefold())
            if overlap is not None:
                gap = 'GitHub ' + overlap + ': open and closed readings disagree'
                if gap not in gaps:
                    gaps.append(gap)
                closed_incomplete = True
                continue
            day = dt.datetime.fromtimestamp(when, CHINA)
            ident = issue(item, 'done', 'GitHub: closed ' + _iso(when),
                          'Closed ' + MONTHS[day.month - 1] + ' ' + str(day.day), closed_at=_iso(when))
            if not ident:
                closed_incomplete = True
            else:
                prior = github_issues.get(ident, {}).get('closed_at')
                closed_incomplete |= prior is not None and prior != rows[ident]['closed_at']
                github_issues[ident] = rows[ident]
    # Pod names a repository as owner/name or as its log-directory key (ce_pod_reads._in): both resolve to GitHub's.
    known = {}
    for item in _list(data.get('github')) + closed:
        name = (item.get('repository') or {}).get('nameWithOwner') if isinstance(item, dict) else None
        if isinstance(name, str) and SLUG.fullmatch(name):
            known.update({name: name, key(name): name})
    resolve = lambda repository: known.get(repository) or (repository if SLUG.fullmatch(repository) else None)
    # Which records could not be read: rows they would place are never inferred to have no record.
    if 'github' not in data or len(_list(data.get('github'))) >= 1000:
        incomplete.append('github')
    if closed_incomplete:
        incomplete.append('closed')
    pod = data.get('pod')
    if not isinstance(pod, list) or any(not isinstance(r, Row) for r in pod):
        pod = None
    unread = {resolve(r.repository) for r in pod or () if r.problem}
    if pod is None or None in unread:
        incomplete.append('pod')
    else:
        incomplete += ['pod:' + _repo(name) for name in sorted(unread)]
    for row in rows.values():
        if row['lane'] != 'later':
            continue
        if 'pod' in incomplete or 'pod:' + row['repo'] in incomplete:
            row.update(lane='unknown', next='Pod could not be read; whether an objective places it is unknown')
            timeline[row['id']]['binding_unavailable'] = True
            if getattr(read, 'observe_pod', None):
                row['activity'] = 'unknown'
        elif any(lead.get('state') not in (None, 'retired') for lead in leads.get(row['repo'], ())):
            row['next'] = 'Not started: the ' + row['repo'] + ' lead plans it'
        else:
            row['next'] = 'No lead for this repository' if 'roles' in data else 'Repository lead could not be read'
    work_state = {}
    tasks = _work_bindings(read, gaps, state=work_state) if pod else {}
    observed, checks, rejected = _pod_observations(read, data, pod, tasks, work_status, previous, now, gaps,
                                                   is_halted=is_halted, on_cleanup_unknown=halt_native)
    operations = [op for op in _list(data.get('operations')) if isinstance(op, dict)]
    deadline = time.monotonic() + 8
    pods, coordinators, admitted_pod_targets, absent_work_targets = set(), [], {}, set()
    open_pod_bindings = {}
    for open_row in pod or ():
        if open_row.problem or not open_row.run or not open_row.branch:
            continue
        open_item = _pod_item(open_row)
        if not open_item:
            continue
        open_ref = (key(open_row.repository), open_row.worktree, open_row.run, open_row.objective)
        open_pod_bindings[open_ref] = None if open_ref in open_pod_bindings else (open_row, open_item)
    for row in pod or ():
        if row.problem:
            continue             # an unreadable objective is a reading gap, never a row
        pods.add(row.worktree)
        repository = resolve(row.repository)
        repo, found = _repo(repository or row.repository), re.fullmatch(r'issue-([1-9][0-9]{0,6})', row.objective)
        ident = repo + '#' + found.group(1) if found and repository else 'pod:' + repo + '/' + row.objective
        if wait_or_hold_numbers and repo == 'os':
            source_number = int(found.group(1)) if found else None
            if source_number is None:
                from ce_pod_reads import pod_objectives_home

                try:
                    source_number = ce_start_ready._objective_issue_number(
                        row,
                        repository or f'{c.OWNER}/os',
                        objectives_dir=pod_objectives_home(home=c.HOME),
                        owner_uid=c.uidgid()[0],
                    )
                except (ce_start_ready.StartReadyRefused, OSError, ValueError):
                    source_number = None
            if source_number in wait_or_hold_numbers:
                wait_or_hold_issues.add(ident)
        link = ('' if not repository else 'https://github.com/' + repository + '/issues/' + found.group(1) if found
                else 'https://github.com/' + repository + '/pull/' + str(row.pr) if row.pr else '')
        base = rows.get(ident) or {'id': ident, 'repo': repo, 'number': int(found.group(1)) if found else None,
                                   'title': line(row.objective, 160), 'url': _url(link),
                                   'opened_short': status.short_time(row.opened, now), 'changed_short': ''}
        item = _pod_item(row)
        exact = _unique_pod(pod, row, item)
        events = list(timeline.get(ident, {}).get('events', []))
        if exact:
            events.append(_event('pod', 'opened', row.opened))
        if base.get('lane') == 'done':
            timeline[ident] = _timeline_entry(events)
            continue
        task_binding = (key(row.repository), row.worktree, row.run, row.objective)
        task = tasks.get(task_binding)
        same_place = [ref for ref in tasks if ref[1] == row.worktree or ref[2] == row.run]
        same_binding_scope = [ref for ref in tasks if ref[1] == row.worktree or ref[2] == row.run
                              or (ref[0] == task_binding[0] and ref[3] == row.objective)]
        exact_task = task if same_binding_scope == [task_binding] else None
        probed = exact and item['id'] in observed
        seen = observed[item['id']] if probed else {}
        if seen.get('state') == 'closed':
            continue
        holder = seen.get('holder')
        report = seen.get('report') or {}
        if seen.get('state') == 'working' and report.get('state') == 'idle':
            report = {}
        shared_report = not exact and _shared_pod_report_target(pod, row, item)
        # A shared Run can verify a named report independently of the worktree's activity.
        placement = _pod_work_row(row, task if exact else None, work_status, now, holder=False if shared_report else holder,
                                  item=item if exact or shared_report else None, proved=proved, report=report if holder else None)
        if exact or _listed_pod_objective(pod, row, item):
            placement['pod_objective'] = True
        else:
            placement.pop('pod_hold', None)
        if row.run:
            if exact:
                coordinators.append((item, exact_task, seen, ident))
            placement.update(holder_facts(holder, 'Coordinator'))
            if placement.get('report_state') and not probed:
                placement.update(holder='Coordinator', holder_gap='')
            if not exact or probed or item['id'] in rejected:
                placement['activity'] = seen.get('state') or 'unknown'
            if seen.get('silent_short'):
                placement.update(silent_short=seen['silent_short'], silent_kind=seen['state'])
                if silent_proofs is not None and 'silent_proof' in seen:
                    private_proofs[ident] = seen['silent_proof']
            if not exact and status.PANE_GAP not in gaps:
                gaps.append(status.PANE_GAP)
        put(dict(base, **placement), 'Pod 0.22 objective ' + row.objective + ' in ' + _where(row.worktree),
            (details.get(ident) or {}).get('labels', ''))
        if (not work_state.get('malformed')
                and _admitted_pod_target(pod, row, item, tasks, operations, rejected, open_pod_bindings, exact=exact)):
            admitted_pod_targets[(key(row.repository), row.objective, row.run)] = (item, ident)
        binding_unavailable = True
        pod_assignments = []
        if exact and row.run:
            if (row.branch and item and item['id'] not in rejected
                    and work_state.get('readable') is True and not work_state.get('malformed')
                    and task_binding not in tasks and not same_binding_scope):
                absent_work_targets.add((key(row.repository), row.objective, row.run))
            allow_pod_chronology = (
                bool(row.branch) and bool(repository) and item['id'] not in rejected
                and not work_state.get('malformed') and not (same_place and not exact_task)
            )
            facts, binding_unavailable = _pod_timeline(
                read, dict(item, branch=row.branch), exact_task, seen, proved, operations,
                row=row if allow_pod_chronology else None,
                repository=repository if allow_pod_chronology else None,
                orca=data.get('orca') if allow_pod_chronology else None,
                now=now,
                assignments=pod_assignments,
            )
            binding_unavailable = binding_unavailable or bool(same_place and not exact_task)
            events.extend(facts)
        elif shared_report and (proof := proved.get(item['id'])):
            events.extend(_report_events(read, proof['item'], proof))
        same_review_read = (row.assignment_records is not None and seen.get('review_evidence')
                            == st.digest([row.target, row.assignment_records]))
        if same_review_read:
            notes = seen.get('review_notes', {})
            for assignment in pod_assignments:
                note = notes.get(assignment['assignment'])
                if note and note[0] == assignment.get('verdict'):
                    assignment['review_reason'] = line(note[1], 240)
        entry = timeline[ident] = _timeline_entry(events, binding=binding_unavailable, assignments=pod_assignments)
        if (exact and row.run and allow_pod_chronology and (pod_assignments or row.assignment_records == ())
                and base.get('number') is not None):
            entry['task_worktree'] = str(Path(row.worktree).relative_to(c.WORKTREES))
            if same_review_read and 'review_limit' in seen:
                entry['review_limit'] = seen['review_limit']
    for ident in wait_or_hold_issues:
        row = rows.get(ident)
        if row is not None and row.get('lane') != 'done':
            rows.pop(ident, None)
            details.pop(ident, None)
            timeline.pop(ident, None)
    for role in role_rows:
        if not isinstance(role, dict):
            continue
        if role.get('role') == 'lead' and role.get('state') == 'running' and not role.get('pending'):
            project = _text(role.get('project'))
            binding = {k: role.get(k) for k in lead_fields}
            report = work_status('role:lead:' + project, **binding) or {}
            reason = line(report.get('reason'), 240) if report.get('state') == 'idle' else ''
            if report:
                holder = lead_holder(role, binding)
                ident = 'role:' + project + '/lead'
                label = _role_label(role)
                if reason:
                    lead_idle[ident] = reason
                put({'id': ident, 'lane': 'now', 'repo': project, 'number': None, 'title': label,
                     'url': '', 'who': label, 'next': reason or line(report.get('next_step')), 'idle_reason': reason,
                     'changed_short': status.short_time(role.get('updated_at'), now),
                     **holder_facts(holder, label, role), **_report_facts(report, now)}, 'Work status report')
                proof = proved.get('role:lead:' + project)
                if (proof and len(leads.get(project, ())) == 1 and not role.get('exit_proof')
                        and holder is not False and (not holder or holder[0]['connected'])):
                    timeline[ident] = _timeline_entry(_report_events(read, proof['item'], proof))
                else:
                    timeline[ident] = _timeline_entry([], binding=True)
        if role.get('state') in ('parked', 'unknown', 'failed'):
            ident = _role_id(role)
            put({'id': ident, 'lane': 'paused', 'repo': line(role.get('project') or 'OS', 100), 'number': None,
                 'title': _role_label(role), 'url': '', 'who': _role_label(role),
                 'work_state': role['state'], 'changed_short': status.short_time(role.get('updated_at'), now),
                 'next': line(str(role['state']) + ' (role record; reason ' + str(role.get('reason') or 'not recorded') + ')')},
                'Role record ' + ident)
    for op in operations:
        if not st.OP_ID.fullmatch(str(op.get('id'))):
            continue
        state, capability = op.get('state'), line(op.get('capability') or 'operation', 160)
        settlement = st.role_settlement_label(op)
        delegated = status._dict(op.get('verified_caller')).get('authority') == {'duty': DIRECTOR_DUTY}
        finished = status._transition_time(op) if (delegated and op.get('class') in ('D', 'M', 'R')
                    and state in status.DIGEST_OUTCOMES and state != 'unknown') else None
        if finished and not _recent_settlement(now, finished.timestamp()):
            finished = None
        lane = ('done' if settlement or finished else 'now' if state in ('running', 'starting', 'requested', 'planned')
                else 'paused' if state in ('unknown', 'cancel-requested') else None)
        if lane:
            when = None
            args = op.get('args') if isinstance(op.get('args'), dict) else {}
            repo = line(args.get('project') or 'OS', 100)
            row = {'id': op['id'], 'lane': lane, 'repo': repo, 'number': None, 'title': capability, 'url': '', 'who': '',
                   'opened_short': status.short_time(op.get('created_at'), now),
                   'changed_short': status.short_time(op.get('updated_at'), now),
                   'work_state': state,
                   'next': ('' if lane == 'done' else state + ' (operation record; no automatic replay)' if lane == 'paused'
                            else 'OS finishes the operation.' if state == 'running'
                            else 'OS starts the operation when it is ready.')}
            if settlement:
                if not isinstance(state, str) or state not in st.TERMINAL:
                    continue
                when = next((_seconds(entry.get('at')) for entry in reversed(_list(op.get('history')))
                             if isinstance(entry, dict) and entry.get('state') == state), None)
                if not _recent_settlement(now, when):
                    continue
                row.update(kind='operation', title=f"{op['id']} · {capability} · {settlement}",
                           closed_at=_iso(when, timespec='auto'))
            elif finished:
                when = finished.timestamp()
                row.update(kind='operation', operation_outcome=status.DIGEST_OUTCOMES[state],
                           closed_at=_iso(when, timespec='auto'))
            elif state == 'unknown' and op.get('capability') in ROLE_READBACKS:
                folded.append({key: row[key] for key in ('id', 'repo', 'title')})
                continue
            elif state == 'unknown' and capability.startswith('dev.roles.'):
                actor = settlement_actor(op)
                reason = ' (repository lead could not be read)' if 'roles' not in data else ''
                row.update(who=actor, next=actor + ' checks native evidence and requests settlement' + reason, settle=True)
            put(row, 'Operation ' + op['id'])
            timeline[op['id']] = _timeline_entry(_operation_events(op, settlement=when))
    recovery, detail = _recovery_row(read, gaps)
    if recovery:
        put(recovery, detail)
    work = sorted(rows.values(), key=_order)      # every row; the reply trims what does not fit
    folder_aliases = {}
    role_neighbours = []
    try:
        agents = _agents(data, pods, gaps=gaps, folder_aliases=folder_aliases, role_neighbours=role_neighbours)
    except Exception as error:
        agents = []
        gaps.append('Agents rendering unavailable: ' + type(error).__name__)
    try:
        reports = fixed_role_reports(role_rows, retained, now, gaps.append)
    except Exception as error:
        reports = {}
        gaps.append('Reported role status unavailable: ' + type(error).__name__)
    by_role_id = {_role_id(role): reports[key] for role in role_rows if isinstance(role, dict)
                  and (key := 'role:' + str(role.get('role')) + ':' + str(role.get('project'))) in reports}
    for agent in agents:
        if agent['id'] in lead_idle and agent.get('tab') != 'absent':
            agent['idle_reason'] = lead_idle[agent['id']]
        if agent['id'] in by_role_id:
            agent['reported_status'] = by_role_id[agent['id']]
    if not isinstance(data.get('orca'), dict):
        incomplete.append('orca')
    try:
        role_evidence = _role_evidence(read, data, role_rows, coordinators, role_holder, now, gaps,
                                       fixed_rows=role_evidence, is_halted=is_halted, on_cleanup_unknown=halt_native,
                                       holder_unavailable=holder_unavailable,
                                       state_since_out=native_state_since)
    except Exception:
        gaps.append('Role evidence: unknown')
    folder_rows = []
    has_terminal_reader = getattr(read, 'agent_terminals', None) is not None
    terminal_evidence = {}
    if terminal_observation is not None or (not terminal_attempted and not is_halted()
                                             and has_terminal_reader):
        admitted_coordinators = [entry for entry in coordinators if entry[0]['id'] not in rejected]
        try:
            facts = _agent_facts(read, data, role_rows, admitted_coordinators, pod, role_evidence, rows, now,
                                 gaps=gaps, reports=retained, is_halted=is_halted, on_cleanup_unknown=halt_native,
                                 pod_targets=admitted_pod_targets, absent_work_targets=absent_work_targets,
                                 folder_rows=folder_rows, terminal_observation=terminal_observation,
                                 terminal_evidence=terminal_evidence)
        except ReadCleanupUnknown as error:
            halt_native(error)
        except Exception as error:
            gaps.append('Agents facts unavailable: ' + type(error).__name__)
        else:
            bound_roles = [agent for agent in agents if agent['id'].startswith('role:')
                           and facts.get(agent['id'], {}).get('handle')]
            role_handles = {facts[agent['id']]['handle'] for agent in bound_roles}
            bound_role_paths = {agent['path'] for agent in bound_roles}
            agents.extend(row for row in role_neighbours if row['path'] in bound_role_paths
                          and facts.get(row['id'], {}).get('_observed_live_pane') is True
                          and (handle := facts.get(row['id'], {}).get('handle')) and handle not in role_handles)
            _apply_agent_facts(agents, facts)
            if folder_rows:
                verified = {seat['id'] for seat in folder_rows
                            if seat.get('assigned_role') in ('analyst', 'designer')}
                agents = [agent for agent in agents if folder_aliases.get(agent['id']) not in verified]
                agents.extend(folder_rows)
    if has_terminal_reader:
        _reconcile_running_role_absence(role_evidence, role_rows, terminal_evidence)
    _attach_verified_state_since(agents, native_state_since, terminal_evidence=terminal_evidence)
    owner_wait_rows = None
    if isinstance(pod, list) and any(
            isinstance(r, pod_reads.Row) and isinstance(r.waits, (tuple, list))
            and any(isinstance(w, pod_reads.Wait) and w.type == 'owner' for w in r.waits)
            for r in pod):
        owner_idents = [
            w.value for r in pod
            if isinstance(r, pod_reads.Row) and isinstance(r.waits, (tuple, list))
            for w in r.waits if isinstance(w, pod_reads.Wait) and w.type == 'owner'
        ]
        if hasattr(read, 'owner_wait_requests'):
            try:
                owner_wait_rows = read.owner_wait_requests(owner_idents)
            except Exception:
                owner_wait_rows = None
        elif hasattr(read, 'owner_requests'):
            try:
                owner_wait_rows = read.owner_requests
            except Exception:
                owner_wait_rows = None
        elif isinstance(data.get('owner_requests'), (list, dict)):
            owner_wait_rows = data['owner_requests']
    observed_release_titles = _release_issue_titles(
        work,
        github_items=[item for item in closed if isinstance(item, dict) and owned_issue(item)],
    )
    retained_release_names = _retained_release_issue_names(previous)
    pod_waits = _pod_waits(pod, resolve, owner_requests=owner_wait_rows, owner_warnings=_read_pod_wait_warnings(read, now))
    if pod_waits['status'] == 'ok' and (doubtful := _doubtful_waits(pod)):
        gaps.append('Pod waits: unknown for ' + ', '.join(doubtful) + ' (open in several repositories)')
    snapshot = {'work': work, 'releases': _releases(data, edge), 'agents': agents,
                'details': [details[row['id']] for row in work], 'gaps': gaps, 'incomplete': incomplete, 'folded': folded,
                'pod_inventory_observed': pod is not None, 'pod_hold_reports_observed': reports_observed,
                'pod_waits': pod_waits,
                'pane_checks': checks, 'role_evidence': role_evidence,
                'release_history': _release_history(
                    data.get('release_history'),
                    issue_titles=observed_release_titles,
                    retained_issue_names=retained_release_names,
                ),
                'timeline': _timeline(work, timeline)}
    if not closed_incomplete:
        try:
            snapshot['closed_7d'] = _closure_counts(github_issues.values(), now)
        except Exception as error:
            gaps.append('Closure counts unavailable: ' + type(error).__name__)
    kpi_sample = _kpi_daily_sample(
        work,
        requests=data.get('requests') if 'requests' in data else None,
        work_complete='github' not in incomplete and 'pod' not in incomplete and not getattr(read, '_native_halted', False),
        requests_complete='requests' in data and isinstance(data.get('requests'), list) and not getattr(read, '_native_halted', False),
    )
    kpi_daily = _update_kpi_daily(previous, kpi_sample, now=now)
    if kpi_daily:
        snapshot['kpi_daily'] = kpi_daily
    if silent_proofs is not None:
        silent_proofs.extend(private_proofs[row['id']] for row in work
                             if row.get('silent_short') and row['id'] in private_proofs)
    return snapshot


def _order(row):
    return LANES.index(row['lane']), row['repo'].lower(), row['number'] or 10 ** 9, row['id']


def _closure_counts(work, now):
    today = dt.datetime.fromtimestamp(now, CHINA).date()
    first = today - dt.timedelta(days=DONE_DAYS - 1)
    counts = {}
    for row in work:
        if not ROW_ID.fullmatch(row['id']):
            continue
        counts.setdefault(row['repo'], 0)
        when = _seconds(row.get('closed_at'))
        if row['lane'] == 'done' and when is not None and when <= now and dt.datetime.fromtimestamp(when, CHINA).date() >= first:
            counts[row['repo']] += 1
    return {'from': first.isoformat(), 'through': today.isoformat(), 'as_of': _iso(now), 'by_project': counts}


def _terminal_node(terminal):
    from ce_coordinator_launch import (
        _is_analysts_root_path, _valid_clean_terminal_token, _valid_raw_workspace_id,
    )

    place, tab, leaf, agent = (terminal.get(key) for key in ('worktreePath', 'tabId', 'leafId', 'agentIdentity'))
    if (terminal.get('executionHostId') == 'local' and terminal.get('connected') is True
            and terminal.get('orphaned') is False
            and all(_is_valid_utf8(value) and value for value in (place, tab, leaf, agent))):
        if _is_analysts_root_path(place):
            wid = terminal.get('worktreeId')
            if (not _valid_raw_workspace_id(wid)
                    or not _valid_clean_terminal_token(tab, forbid_colon=True)
                    or not _valid_clean_terminal_token(leaf, forbid_colon=True)):
                return None
            return _orca_folder_agent_id(wid, tab + ':' + leaf)
        return _orca_agent_id(place, tab + ':' + leaf)
    return None


def _terminal_branch(terminal):
    return _text(terminal.get('branch')).removeprefix('refs/heads/')


def _same_agent_terminal(earlier, current):
    branch = _terminal_branch(current)
    return (branch and _terminal_branch(earlier) == branch and bool(current.get('incarnationId'))
            and all(earlier.get(key) == current.get(key) for key in (
                'handle', 'incarnationId', 'worktreePath', 'tabId', 'leafId', 'executionHostId',
                'agentIdentity', 'connected', 'orphaned')))


def _agent_issue(work, place):
    issue = work['id'] if ROW_ID.fullmatch(work['id']) else ''
    return {'issue': issue, 'issue_url': work.get('url', '') if issue else '', 'issue_title': work['title'] if issue else '',
            'group': _where(place), 'group_task': Path(place).name}


def _coordinator_objective_facts(terminals, pod, rows, facts, run_holder, context, project_for, retitle):
    """Share the current Pod issue label between the native coordinator tab and the map."""
    from ce_orca_names import tab_title, title_problems

    by_project = {}
    for node, pane in terminals.items():
        if (not pane or facts.get(node, {}).get('assigned_role') not in (None, 'coordinator')
                or title_problems(pane.get('title'), 'coordinator')):
            continue
        project = project_for(pane['worktreePath'])
        if project:
            by_project.setdefault(project, []).append((node, pane))

    for project, panes in by_project.items():
        try:
            objectives = pod_reads.listed(pod, c.OWNER + '/' + project)
        except pod_reads.Problem:
            continue
        by_handle = {}
        for objective in objectives:
            if objective.run:
                handle = run_holder(objective.run)
            else:
                matches = [pane['handle'] for _, pane in panes if pane['worktreePath'] == objective.worktree
                           and objective.branch and _terminal_branch(pane) == objective.branch]
                handle = matches[0] if len(matches) == 1 else None
            if handle:
                by_handle.setdefault(handle, []).append(objective)

        for node, pane in panes:
            active = by_handle.get(pane['handle'])
            if not active:
                continue
            try:
                ranked = [(context(row), row.opened or '', row.objective, row.run) for row in active]
            except pod_reads.Problem:
                continue
            (_, issue), _, _, chosen_run = max(ranked, key=lambda entry: (entry[0][0], entry[1], entry[2]))
            if issue is None:
                continue
            work_id = f'{project}#{issue}'
            work = rows.get(work_id) or {
                'id': work_id, 'title': f'Issue #{issue}',
                'url': f'https://github.com/{c.OWNER}/{project}/issues/{issue}',
            }
            job = f'#{issue}' + (f' +{len(active) - 1}' if len(active) > 1 else '')
            current_title = pane['title']
            model, effort = current_title.split(' │ ')[1].split('/')
            title = tab_title('coordinator', model=model, effort=effort, topic=job)
            card = current_title.split(' │ ')[-1]
            if card.startswith('⚑ '):
                title += ' │ ' + card
            if title != current_title:
                try:
                    retitle(project, pane, title)
                except (OSError, ValueError, TimeoutError):
                    # The map still has the current objective. The next refresh can retry Orca.
                    pass
            values = facts.setdefault(node, {})
            values.pop('_direct_coordinator', None)
            values.update(_agent_issue(work, pane['worktreePath']), tab_title=title,
                          agent_title=work['title'], assigned_role='coordinator',
                          **({'run': chosen_run} if chosen_run else {}))


def _canonical_abs_path(value):
    if not isinstance(value, str) or not value.startswith('/') or '\0' in value:
        return ''
    norm = os.path.normpath(value)
    if norm != value or value == '/':
        return ''
    if any(part in ('', '.', '..') for part in Path(value).parts[1:]):
        return ''
    return value


def _local_worktree_paths(data, runtime):
    """Map unique `worktreeId -> canonical path` from a complete local `data['orca']` inventory, else None."""
    from ce_admin_fam_pod import complete_local_scope

    inventory = status._dict(data.get('orca'))
    trees = inventory.get('worktrees')
    if (inventory.get('runtime') != runtime
            or not isinstance(trees, list)
            or type(inventory.get('totalCount')) is not int or inventory['totalCount'] != len(trees)
            or inventory.get('truncated') is not False
            or not complete_local_scope(inventory.get('hostScope'))):
        return None
    by_id, id_counts, path_counts = {}, {}, {}
    for tree in trees:
        if not isinstance(tree, dict):
            return None
        wid = tree.get('worktreeId')
        if isinstance(wid, str) and wid:
            id_counts[wid] = id_counts.get(wid, 0) + 1
        if tree.get('hostId') != 'local':
            continue
        path = _canonical_abs_path(tree.get('path'))
        if not path:
            continue
        path_counts[path] = path_counts.get(path, 0) + 1
        if isinstance(wid, str) and wid:
            by_id[wid] = path
    return {
        wid: path for wid, path in by_id.items()
        if id_counts.get(wid) == 1 and path_counts.get(path) == 1
    }


def _helper_inventory(data, paths):
    """Index local placements and activity that can claim the same Board pane."""
    if paths is None:
        return None

    trees, panes = {}, {}
    inventory = data['orca']
    hosts = inventory['hostScope']['hostIds']
    for tree in inventory['worktrees']:
        host = tree.get('hostId')
        if not isinstance(host, str) or host not in hosts:
            return None
        agents = tree.get('agents')
        if host == 'local':
            wid = tree.get('worktreeId')
            if isinstance(wid, str) and wid in paths:
                trees[wid] = tree
            unverified = tree.get('unverifiableTerminalCount')
            if unverified is not None and (type(unverified) is not int or unverified != 0):
                return None
            live = tree.get('liveTerminalCount')
            if agents is None and unverified == 0 and type(live) is int and live == 0:
                continue
            if not isinstance(agents, list):
                return None
            # Orca counts ordinary shells among live terminals, separately from agent activity.
            if live is not None and (type(live) is not int or live < 0):
                return None
        for agent in _list(agents):
            pane = status._dict(agent).get('paneKey')
            if not _text(pane):
                if host == 'local':
                    return None
                continue
            panes[pane] = None if pane in panes else (tree, agent)
    return trees, panes


def _helper_pane_agrees(panes, current, tree):
    pane = current['tabId'] + ':' + current['leafId']
    if pane not in panes:
        # Worker-show can establish placement without activity. Facts cannot create a card.
        return True
    claim = panes[pane]
    return (claim is not None and claim[0] is tree
            and _same_supported_agent(claim[1].get('agentType'), current.get('agentIdentity'))
            and claim[1].get('address') in (None, '', current['handle']))


def _git_worktree_id_agrees(tree):
    wid = tree['worktreeId']
    return '::' not in wid or bool(_text(tree.get('repoId'))) and wid == tree['repoId'] + '::' + tree['path']


def _helper_endpoint_agrees(current, result, instance, repo):
    wid = current['worktreeId']
    worker = status._dict(result.get('worker'))
    shown = status._dict(result.get('terminal'))
    options = status._dict(worker.get('startOptions'))
    pane = current['tabId'] + ':' + current['leafId']
    return (all(value in (None, wid) for value in (
                shown.get('worktreeId'), worker.get('worktreeId'), options.get('resolvedWorktreeId')))
            and all(term.get('paneKey') in (None, pane) and term.get('repoId') in (None, repo)
                    and all(term.get(key) in (None, instance) for key in (
                        'worktreeInstanceId', 'instanceId', 'lineageWorktreeInstanceId'))
                    for term in (current, shown)))


def _helper_placement(inventory, current, result, *, anchor, anchor_terminal=None):
    """Prove one current worktree and, when needed, its exact parent generation."""
    if inventory is None:
        return None
    trees, panes = inventory
    wid = current.get('worktreeId')
    tree = trees.get(wid) if isinstance(wid, str) else None
    branch = _terminal_branch(current)
    if (not tree or tree['path'] != current['worktreePath'] or not branch or _terminal_branch(tree) != branch
            or not _git_worktree_id_agrees(tree)):
        return None
    worker = status._dict(result.get('worker'))
    dispatch = status._dict(result.get('dispatch'))
    options = status._dict(worker.get('startOptions'))
    mode = options.get('worktree')
    direct = tree['path'] == anchor[0]
    instance = tree.get('worktreeInstanceId')
    repo = tree.get('repoId')
    if (anchor_terminal is None and (dispatch.get('status') not in (None, 'dispatched')
                                    or dispatch.get('completedAt') is not None
                                    or worker.get('state') not in (None, 'ready'))):
        return None
    if (not _helper_endpoint_agrees(current, result, instance, repo)
            or any(tree.get(key) not in (None, instance) for key in ('instanceId', 'lineageWorktreeInstanceId'))
            or options.get('terminal') not in (None, current['handle'])
            or (options.get('agent') is not None
                and not _same_supported_agent(options['agent'], current.get('agentIdentity')))
            or not _helper_options_agree(mode, options.get('resolvedWorktreeId'), tree, direct)
            or not _helper_pane_agrees(panes, current, tree)):
        return None
    parent_id = wid if direct else tree.get('parentWorktreeId')
    parent = trees.get(parent_id) if isinstance(parent_id, str) else None
    if (not parent or (parent['path'], _terminal_branch(parent)) != anchor or not _git_worktree_id_agrees(parent)
            or (anchor_terminal is not None and (
                anchor_terminal.get('worktreeId') != parent_id
                or not _helper_endpoint_agrees(anchor_terminal, {}, parent.get('worktreeInstanceId'),
                                               parent.get('repoId'))))):
        return None
    if direct:
        return tree
    if (tree.get('isMainWorktree') is not False
            or not _text(repo) or parent.get('repoId') != repo
            or not _text(instance) or tree.get('lineageWorktreeInstanceId') != instance
            or not _text(parent.get('worktreeInstanceId'))
            or any(parent.get(key) not in (None, parent['worktreeInstanceId'])
                   for key in ('instanceId', 'lineageWorktreeInstanceId'))
            or tree.get('parentWorktreeInstanceId') != parent['worktreeInstanceId']):
        return None
    children = parent.get('childWorktreeIds')
    if children is not None and (not isinstance(children, list) or children.count(wid) != 1):
        return None
    return tree


def _helper_options_agree(mode, resolved, tree, direct):
    if mode in (None, 'current', 'active', 'new-child', 'new-top-level'):
        return mode is None or mode in (('current', 'active') if direct else ('new-child',))
    if not isinstance(mode, str):
        return False
    if mode.startswith('id:'):
        return mode == 'id:' + tree['worktreeId']
    if mode.startswith('path:'):
        return mode == 'path:' + tree['path']
    if mode.startswith('branch:'):
        return mode.removeprefix('branch:').removeprefix('refs/heads/') == _terminal_branch(tree)
    return resolved == tree['worktreeId']


_ROSTER_READY_STATES = frozenset({'working', 'resting', 'prompt', ''})
_DESIGNER_ROSTER_STATES = frozenset({'working', 'resting', 'prompt'})


def _designer_roster_state(roster_doc, runtime, d_term, a_term, expected_run):
    """Return verified live roster state (`working`, `resting`, `prompt`) for a Designer seat, or None."""
    from ce_work import wake

    if (not isinstance(roster_doc, dict) or not isinstance(roster_doc.get('agents'), list)
            or not isinstance(roster_doc.get('dispatch_proofs'), dict)):
        return None
    if not isinstance(runtime, str) or not runtime or not isinstance(expected_run, str) or not expected_run:
        return None
    if not isinstance(d_term, dict) or not isinstance(a_term, dict):
        return None
    a_handle = a_term.get('handle')
    d_handle = d_term.get('handle')
    tab_id, leaf_id = d_term.get('tabId'), d_term.get('leafId')
    d_incarnation = status._pane_incarnation(d_term)
    d_wt_id = d_term.get('worktreeId')
    d_wt_path = _canonical_abs_path(d_term.get('worktreePath'))
    if (not all(isinstance(v, str) and v for v in (a_handle, d_handle, tab_id, leaf_id, d_incarnation, d_wt_id, d_wt_path))
            or d_handle == a_handle):
        return None
    pane_key = tab_id + ':' + leaf_id
    proofs = roster_doc['dispatch_proofs']
    indexed_rows = [
        (idx, row) for idx, row in enumerate(roster_doc['agents'])
        if isinstance(row, dict) and row.get('kind') != 'service'
    ]
    dispatch_counts, task_counts, key_counts, handle_counts = {}, {}, {}, {}
    matched = None
    for idx, row in indexed_rows:
        did = row.get('dispatch_id')
        rid = row.get('run_id')
        tid = row.get('task_id')
        handle = row.get('handle')
        if isinstance(did, str) and did:
            dispatch_counts[did] = dispatch_counts.get(did, 0) + 1
        if isinstance(tid, str) and tid:
            task_counts[tid] = task_counts.get(tid, 0) + 1
        if all(isinstance(v, str) and v for v in (rid, tid, did)):
            key = (rid, tid, did)
            key_counts[key] = key_counts.get(key, 0) + 1
        if isinstance(handle, str) and handle and _text(row.get('state')).lower() not in _ROSTER_INACTIVE_STATES:
            handle_counts[handle] = handle_counts.get(handle, 0) + 1
            if handle == d_handle:
                matched = (idx, row)
    if matched is None or handle_counts.get(d_handle) != 1:
        return None
    idx, row = matched
    state = row.get('state')
    if state not in _DESIGNER_ROSTER_STATES:
        return None
    rid, tid, did = row.get('run_id'), row.get('task_id'), row.get('dispatch_id')
    if (not all(isinstance(v, str) and v for v in (rid, tid, did))
            or rid != expected_run or row.get('parent_handle') != a_handle):
        return None
    key = (rid, tid, did)
    if dispatch_counts.get(did) != 1 or task_counts.get(tid) != 1 or key_counts.get(key) != 1:
        return None
    roster_wt = row.get('worktree')
    if isinstance(roster_wt, str) and roster_wt:
        wt_tail = d_wt_id.split('::', 1)[1] if '::/' in d_wt_id else ''
        if _canonical_abs_path(roster_wt) != d_wt_path and (not wt_tail or roster_wt != wt_tail):
            return None
    elif roster_wt not in ('', None):
        return None
    proof_hash = proofs.get(idx) if idx in proofs else proofs.get(str(idx))
    if not isinstance(proof_hash, str) or not proof_hash:
        return None
    expected_proof = wake.roster_dispatch_proof(
        run_id=rid,
        task_id=tid,
        dispatch_id=did,
        runtime_epoch=runtime,
        assignee_handle=d_handle,
        worker_terminal_handle=d_handle,
        pane_key=pane_key,
        process_incarnation=d_incarnation,
        worktree_id=d_wt_id,
    )
    if not expected_proof or expected_proof != proof_hash:
        return None
    return state


def _roster_worker_index(roster_doc, handles, by_node):
    """Index unique ready-phase native-roster dispatches and their private companion proof hashes.

    The route display does not use the roster's legacy model, effort, pool or route_source fields.
    Returns `(live_rows_by_key, proved_by_key, complete)` where:
      - `live_rows_by_key` maps `(run_id, task_id, dispatch_id) -> (idx, row)` for unique ready-phase rows
      - `proved_by_key` maps `(run_id, task_id, dispatch_id) -> (idx, row, proof_hash)` when private proof
        and unique live local terminal binding exist.
    """
    if not isinstance(roster_doc, dict) or not isinstance(roster_doc.get('agents'), list):
        return {}, {}, False
    proofs = roster_doc.get('dispatch_proofs')
    if not isinstance(proofs, dict):
        return {}, {}, False
    complete = roster_doc.get('truncated') is False and all(isinstance(row, dict) for row in roster_doc['agents'])
    indexed_rows = [
        (idx, row) for idx, row in enumerate(roster_doc['agents'])
        if isinstance(row, dict) and row.get('kind') != 'service'
    ]
    dispatch_counts, task_counts, key_counts, handle_counts = {}, {}, {}, {}
    for _idx, row in indexed_rows:
        did = row.get('dispatch_id')
        rid = row.get('run_id')
        tid = row.get('task_id')
        handle = row.get('handle')
        if isinstance(did, str) and did:
            dispatch_counts[did] = dispatch_counts.get(did, 0) + 1
        if isinstance(tid, str) and tid:
            task_counts[tid] = task_counts.get(tid, 0) + 1
        if all(isinstance(v, str) and v for v in (rid, tid, did)):
            key = (rid, tid, did)
            key_counts[key] = key_counts.get(key, 0) + 1
        if isinstance(handle, str) and handle and _text(row.get('state')).lower() not in _ROSTER_INACTIVE_STATES:
            handle_counts[handle] = handle_counts.get(handle, 0) + 1
    live_rows, proved = {}, {}
    for idx, row in indexed_rows:
        if row.get('state') not in _ROSTER_READY_STATES:
            continue
        rid, tid, did, handle = (row.get(k) for k in ('run_id', 'task_id', 'dispatch_id', 'handle'))
        if not all(isinstance(v, str) and v for v in (rid, tid, did, handle)):
            continue
        key = (rid, tid, did)
        if (dispatch_counts.get(did) != 1 or task_counts.get(tid) != 1
                or key_counts.get(key) != 1 or handle_counts.get(handle) != 1):
            continue
        live_rows[key] = (idx, row)
        proof_hash = proofs.get(idx) if idx in proofs else proofs.get(str(idx))
        if not isinstance(proof_hash, str) or not proof_hash:
            continue
        node, current = handles.get(handle, (None, {}))
        if not node or by_node.get(node) is not current:
            continue
        proved[key] = (idx, row, proof_hash)
    return live_rows, proved, complete


def _roster_worker_node(proved_entry, runtime, key, handles, by_node, local_worktrees):
    """Verify exact live terminal + canonical local inventory binding via private companion proof hash."""
    from ce_work import wake

    if local_worktrees is None:
        return None
    _idx, roster_row, proof_hash = proved_entry
    run, task, dispatch = key
    handle = roster_row['handle']
    node, current = handles[handle]
    if by_node.get(node) is not current:
        return None
    pane_key = current['tabId'] + ':' + current['leafId']
    expected_inc = status._pane_incarnation(current)
    current_wt_id = current.get('worktreeId')
    current_wt_path = _canonical_abs_path(current.get('worktreePath'))
    if (not expected_inc or not isinstance(current_wt_id, str) or not current_wt_id or not current_wt_path):
        return None
    inv_path = local_worktrees.get(current_wt_id)
    if not inv_path or inv_path != current_wt_path:
        return None
    if '::/' in current_wt_id and _canonical_abs_path(current_wt_id.split('::', 1)[1]) != current_wt_path:
        return None
    roster_wt = roster_row.get('worktree')
    if isinstance(roster_wt, str) and roster_wt:
        if _canonical_abs_path(roster_wt) != current_wt_path:
            return None
    elif roster_wt not in ('', None):
        return None
    expected_proof = wake.roster_dispatch_proof(
        run_id=run,
        task_id=task,
        dispatch_id=dispatch,
        runtime_epoch=runtime,
        assignee_handle=handle,
        worker_terminal_handle=handle,
        pane_key=pane_key,
        process_incarnation=expected_inc,
        worktree_id=current_wt_id,
    )
    if not expected_proof or expected_proof != proof_hash:
        return None
    return node


def _worker_launch_claim(result):
    from ce_work.live_feed import observed_worker_launch

    return observed_worker_launch(status._dict(result.get('worker')).get('startOptions'))


def _launch_claim_agrees(claim, route):
    """True when observed launch evidence is absent or agrees with `route` (including agent-only claims)."""
    if claim is None:
        return True
    if not isinstance(claim, dict):
        return False
    if not claim.get('model') and not claim.get('effort'):
        return _same_supported_agent(claim.get('agent'), route['agent'])
    return claim == route


def _verified_helper_route(inventory, current, result, *, anchor, anchor_terminal=None, assignment=None):
    """Gate an exact worker's route on current placement and corroborating launch evidence."""
    from ce_work.live_feed import observed_worker_launch

    launch = _worker_launch_claim(result)
    route = launch if assignment is None else observed_worker_launch({'launch': {'effective': assignment}})
    if (not route or not route['model'] or not route['effort']
            or not _same_supported_agent(route['agent'], current.get('agentIdentity'))
            or not _launch_claim_agrees(launch, route)
            or not _helper_placement(inventory, current, result, anchor=anchor, anchor_terminal=anchor_terminal)):
        return None
    return route


def _agent_worker_entries(pod, work_by_run, *, valid_targets=None):
    """Collect globally unique candidate `(objective, assignment, task, dispatch)` claims before slicing."""
    non_problem = [row for row in (pod or ()) if not row.problem]
    all_rows = sorted((row for row in non_problem if row.run), key=lambda row: row.objective)
    dispatch_counts, task_counts, obj_assignment_counts = {}, {}, {}
    for objective in non_problem:
        obj_id = (pod_reads.key(objective.repository), objective.objective, objective.run)
        for assignment, task, dispatch in objective.unaccepted:
            if assignment:
                obj_assignment_counts[(obj_id, assignment)] = obj_assignment_counts.get((obj_id, assignment), 0) + 1
            if task:
                task_counts[task] = task_counts.get(task, 0) + 1
            if dispatch:
                dispatch_counts[dispatch] = dispatch_counts.get(dispatch, 0) + 1
    entries = []
    for objective in all_rows:
        if not objective.branch:
            continue
        ident = (pod_reads.key(objective.repository), objective.objective, objective.run)
        if valid_targets is not None:
            if ident not in valid_targets:
                continue
        elif objective.run not in work_by_run:
            continue
        for assignment, task, dispatch in objective.unaccepted:
            if (assignment and task and dispatch
                    and obj_assignment_counts.get((ident, assignment)) == 1
                    and task_counts.get(task) == 1
                    and dispatch_counts.get(dispatch) == 1):
                entries.append((objective, assignment, task, dispatch))
    return entries


def _coprime_stride(length, preferred):
    """Choose a rotation stride coprime to `length` near `preferred` so every index reaches the front across refreshes."""
    if length <= 1:
        return 0
    target = max(1, min(preferred, length - 1))
    for delta in range(length):
        for candidate in (target - delta, target + delta):
            if 1 <= candidate < length and math.gcd(candidate, length) == 1:
                return candidate
    return 1


def _rotate_items(items, now, *, preferred=5, window=None):
    if len(items) <= 1:
        return list(items)
    stride = _coprime_stride(len(items), preferred)
    slot = int(now // 300) if window is None else int(window)
    offset = (slot * stride) % len(items)
    return items[offset:] + items[:offset]


def _rotate_slice(items, count, now, *, window=None):
    if count <= 0 or not items:
        return []
    rotated = _rotate_items(items, now, preferred=min(count, 5), window=window)
    return rotated if len(items) <= count else rotated[:count]


def _interleave(first, second):
    out = []
    for idx in range(max(len(first), len(second))):
        if idx < len(first):
            out.append(first[idx])
        if idx < len(second):
            out.append(second[idx])
    return out


def _agent_worker_batch(pod, work_by_run, now, gaps, *, valid_targets=None, live_keys=None,
                        roster_complete=False, entries=None, roster_live_keys=None):
    """Select up to 8 `worker-show` dispatches without starving omitted, no-proof, stale, or under-cap fallback."""
    if entries is None:
        entries = _agent_worker_entries(pod, work_by_run, valid_targets=valid_targets)
    limit = POD_WORKER_SHOW_LIMIT
    window = int(now // 300)
    if live_keys is None:
        if len(entries) > limit and gaps is not None:
            gaps.append(f'Agent assignment coverage: reading {limit} of {len(entries)} this snapshot')
        return _rotate_slice(entries, limit, now)
    proved_entries = [entry for entry in entries if (entry[0].run, entry[2], entry[3]) in live_keys]
    fallback_entries = [entry for entry in entries if (entry[0].run, entry[2], entry[3]) not in live_keys]
    if len(entries) <= limit:
        if fallback_entries and proved_entries:
            turn = window // 2
            fb_rot = _rotate_slice(fallback_entries, len(fallback_entries), now, window=turn)
            pr_rot = _rotate_slice(proved_entries, len(proved_entries), now, window=turn)
            return _interleave(fb_rot, pr_rot) if window % 2 == 0 else _interleave(pr_rot, fb_rot)
        return _rotate_slice(proved_entries or fallback_entries, limit, now)
    if not fallback_entries:
        return _rotate_slice(proved_entries, limit, now)
    if not proved_entries:
        if gaps is not None and not roster_complete:
            gaps.append(f'Agent assignment coverage: reading {limit} of {len(entries)} this snapshot')
        if roster_live_keys:
            unproved_live = [entry for entry in fallback_entries if (entry[0].run, entry[2], entry[3]) in roster_live_keys]
            non_roster = [entry for entry in fallback_entries if (entry[0].run, entry[2], entry[3]) not in roster_live_keys]
            if unproved_live:
                live_part = _rotate_slice(unproved_live, min(len(unproved_live), limit), now)
                rem = limit - len(live_part)
                return live_part + (_rotate_slice(non_roster, rem, now) if rem > 0 else [])
        return _rotate_slice(fallback_entries, limit, now)
    # Reserve bounded worker-show fallback slots even when proved roster entries fill >= 8 (no starvation).
    fallback_quota = min(len(fallback_entries), max(limit // 2, limit - len(proved_entries)))
    live_quota = limit - fallback_quota
    # Balance live-in-roster unproved entries and non-roster fallback without always privileging one subgroup.
    if roster_live_keys:
        unproved_live = [entry for entry in fallback_entries if (entry[0].run, entry[2], entry[3]) in roster_live_keys]
        non_roster = [entry for entry in fallback_entries if (entry[0].run, entry[2], entry[3]) not in roster_live_keys]
        if unproved_live and non_roster and len(fallback_entries) > fallback_quota:
            turn = window // 2
            first_group, second_group = (unproved_live, non_roster) if window % 2 == 0 else (non_roster, unproved_live)
            first_q = min(len(first_group), max(1, (fallback_quota + 1) // 2))
            second_q = min(len(second_group), fallback_quota - first_q)
            if first_q + second_q < fallback_quota:
                first_q = min(len(first_group), fallback_quota - second_q)
            selected_fallback = _interleave(
                _rotate_slice(first_group, first_q, now, window=turn),
                _rotate_slice(second_group, second_q, now, window=turn),
            )
        else:
            selected_fallback = _rotate_slice(fallback_entries, fallback_quota, now)
    else:
        selected_fallback = _rotate_slice(fallback_entries, fallback_quota, now)
    selected_live = _rotate_slice(proved_entries, live_quota, now)
    # Schedule fallback interleaved ahead of proved entries so slow proved pairs cannot starve fallback before 30s.
    return _interleave(selected_fallback, selected_live)


_WORKER_ATTRIBUTION_KEYS = (
    'issue', 'issue_url', 'issue_title', 'group', 'group_task',
    'assigned_role', 'agent_title', 'model', 'effort', 'model_source',
    'effective_route', 'requested_route', 'route_dispatch_id', 'route_skips', 'running_seconds',
    'reviewer_route_reason', 'reviewer_exception',
)


def _read_agent_terminals(read, deadline):
    if (isinstance(read, status.Sources) and 'agent_terminals' not in getattr(read, '__dict__', {})
            and type(read).agent_terminals is status.Sources.agent_terminals):
        return read.agent_terminals(deadline=deadline)
    return read.agent_terminals()


def _agent_facts(read, data, roles, coordinators, pod, evidence, rows, now, *, gaps=None, reports=None,
                 is_halted=None, on_cleanup_unknown=None, pod_targets=None, absent_work_targets=None,
                 folder_rows=None, terminal_observation=None, terminal_evidence=None):
    from ce_hermes_broker import ReadCleanupUnknown
    from ce_shared_fmt import AGENT_STATES

    local_halted = [bool(getattr(read, '_native_halted', False))]
    is_sources = isinstance(read, status.Sources)
    terminal_read_seconds = terminal_observation[1] if terminal_observation is not None else 0
    phase_deadline = time.monotonic() + status.READ_SECONDS - terminal_read_seconds
    work_deadline = phase_deadline

    def remaining_budget():
        return work_deadline - time.monotonic()

    def halted():
        return local_halted[0] or bool(is_halted and is_halted()) or bool(getattr(read, '_native_halted', False))

    def mark_halt(error=None):
        local_halted[0] = True
        if on_cleanup_unknown is not None:
            on_cleanup_unknown(error)
            return
        if error is not None and hasattr(read, '_mark_cleanup_unknown'):
            read._mark_cleanup_unknown(error)
        elif hasattr(read, '_native_halted'):
            read._native_halted = True
        if gaps is not None:
            unit = getattr(error, 'unit', None) if error is not None else None
            if unit is None:
                unit = getattr(read, '_native_halt_unit', None)
            name = unit if isinstance(unit, str) and status.OBSERVE_UNIT.fullmatch(unit) else None
            msg = ('A bounded public read could not be confirmed stopped'
                   + (f' ({name})' if name else '') + '; remaining agents are unknown.')
            if msg not in gaps:
                gaps.append(msg)

    expected_runtime = status._dict(data.get('orca')).get('runtime')
    has_valid_ps = isinstance(expected_runtime, str) and bool(expected_runtime)
    endpoints_only = halted()
    if terminal_observation is not None:
        terminals, runtime, complete = terminal_observation[0]
    else:
        if endpoints_only or not getattr(read, 'agent_terminals', None):
            return {}
        if not has_valid_ps and (not _has_folder_analyst_receipts(remaining_budget=remaining_budget)
                                 or halted() or remaining_budget() < status.MIN_READ_SECONDS):
            return {}
        try:
            terminals, runtime, complete = _read_agent_terminals(read, phase_deadline)
        except ReadCleanupUnknown as error:
            mark_halt(error)
            return {}
        if halted():
            mark_halt(None)
            return {}
    if not complete or not isinstance(runtime, str) or not runtime:
        raise ValueError('Agent terminal inventory is incomplete or from another Orca runtime')
    ps_runtime_ok = has_valid_ps and runtime == expected_runtime
    observed_at = getattr(read, 'agent_terminals_at', None)
    if not status._dated(observed_at):
        observed_at = now
    from ce_coordinator_launch import _is_analysts_root_path, folder_terminal_identity

    folder_inventory_ok = isinstance(terminals, list) and all(isinstance(t, dict) for t in terminals)
    handles, by_node = {}, {}
    handle_counts, incarnation_counts, pane_counts, pane_key_counts = {}, {}, {}, {}
    workspace_counts = {}
    raw_handle_unknown = False
    raw_folder_wid_unknown = False
    raw_folder_candidates = []
    for terminal in (terminals if isinstance(terminals, list) else ()):
        if not isinstance(terminal, dict):
            continue
        raw_handle = terminal.get('handle')
        if isinstance(raw_handle, str) and raw_handle:
            handle_counts[raw_handle] = handle_counts.get(raw_handle, 0) + 1
        else:
            raw_handle_unknown = True
        raw_wid = terminal.get('worktreeId')
        if isinstance(raw_wid, str) and raw_wid:
            workspace_counts[raw_wid] = workspace_counts.get(raw_wid, 0) + 1
        elif _is_analysts_root_path(terminal.get('worktreePath')):
            raw_folder_wid_unknown = True
        raw_inc = terminal.get('incarnationId')
        if isinstance(raw_inc, str) and raw_inc:
            incarnation_counts[raw_inc] = incarnation_counts.get(raw_inc, 0) + 1
        raw_tab, raw_leaf = terminal.get('tabId'), terminal.get('leafId')
        seen_pks = set()
        if isinstance(raw_tab, str) and raw_tab and isinstance(raw_leaf, str) and raw_leaf:
            pane_counts[(raw_tab, raw_leaf)] = pane_counts.get((raw_tab, raw_leaf), 0) + 1
            seen_pks.add(raw_tab + ':' + raw_leaf)
        raw_pk = terminal.get('paneKey')
        if isinstance(raw_pk, str) and raw_pk:
            seen_pks.add(raw_pk)
        for pk in seen_pks:
            pane_key_counts[pk] = pane_key_counts.get(pk, 0) + 1
        if node := _terminal_node(terminal):
            if _is_analysts_root_path(terminal.get('worktreePath')):
                raw_folder_candidates.append((node, terminal))
            else:
                by_node[node] = None if node in by_node else terminal
                if isinstance(raw_handle, str) and raw_handle:
                    handles[raw_handle] = (node, terminal)
    folder_node_counts = {}
    for node, _terminal in raw_folder_candidates:
        folder_node_counts[node] = folder_node_counts.get(node, 0) + 1
    folder_terminals = []
    if folder_inventory_ok:
        for node, terminal in raw_folder_candidates:
            if folder_node_counts.get(node) != 1:
                continue
            ident = folder_terminal_identity(terminal)
            if (ident is None
                    or handle_counts.get(ident['handle']) != 1
                    or incarnation_counts.get(ident['incarnation_id']) != 1
                    or pane_counts.get((ident['tab_id'], ident['leaf_id'])) != 1
                    or pane_key_counts.get(ident['pane_key']) != 1):
                continue
            folder_terminals.append((node, terminal, ident))

    facts = {}
    roster_state = {'loaded': False, 'doc': None}
    roster_reader = getattr(read, 'agent_roster', None)

    def _get_roster_doc():
        if not roster_state['loaded']:
            roster_state['loaded'] = True
            if roster_reader is not None and not halted():
                try:
                    roster_state['doc'] = roster_reader()
                except Exception:
                    roster_state['doc'] = None
        return roster_state['doc']

    def _emit_folder_pass(git_adoption_reads=0, git_designer_reads=0):
        if not folder_terminals or halted():
            return
        try:
            proved_seats = _folder_agent_seats(
                read, roles, folder_terminals, runtime,
                observed_at=observed_at,
                adoption_reads_used=git_adoption_reads,
                designer_reads_used=git_designer_reads,
                deadline=phase_deadline,
                is_halted=halted,
                on_cleanup_unknown=mark_halt,
                is_sources=is_sources,
                gaps=gaps,
                raw_handle_counts=None if raw_handle_unknown else handle_counts,
                raw_workspace_counts=None if raw_folder_wid_unknown else workspace_counts,
                get_roster=_get_roster_doc,
                folder_ps_states=_folder_ps_states(data, runtime),
            )
        except ReadCleanupUnknown as error:
            mark_halt(error)
            if gaps is not None and FOLDER_BLOCK_GAP not in gaps:
                gaps.append(FOLDER_BLOCK_GAP)
            return
        except Exception:
            if gaps is not None and FOLDER_BLOCK_GAP not in gaps:
                gaps.append(FOLDER_BLOCK_GAP)
            return
        if folder_rows is not None:
            folder_rows.extend(proved_seats)
        else:
            for seat in proved_seats:
                facts[seat['id']] = dict(seat, _folder_seat=True)

    if not ps_runtime_ok:
        if has_valid_ps:
            if not folder_terminals:
                raise ValueError('Agent terminal inventory is incomplete or from another Orca runtime')
            if gaps is not None and 'Agents facts unavailable: ValueError' not in gaps:
                gaps.append('Agents facts unavailable: ValueError')
        _emit_folder_pass()
        return facts
    if terminal_evidence is not None and folder_inventory_ok and not endpoints_only:
        terminal_evidence.update(complete=True, runtime=runtime, terminals=terminals)

    endpoint_panes = {}
    if endpoints_only:
        worktrees = _local_worktree_paths(data, runtime) or {}
        for tree in _list(data['orca'].get('worktrees')):
            if not isinstance(tree, dict) or tree.get('hostId') != 'local':
                continue
            wid = tree.get('worktreeId')
            place = worktrees.get(wid) if isinstance(wid, str) else None
            if not place:
                continue
            for agent in _list(tree.get('agents')):
                if isinstance(agent, dict) and _is_valid_utf8(agent.get('paneKey')) and agent['paneKey']:
                    node = _orca_agent_id(place, agent['paneKey'])
                    endpoint_panes[node] = None if node in endpoint_panes else (wid, agent.get('agentType'))

    complete_orca, orca_runtime, orca_locations, _ = _complete_local_orca(data)
    bind_orca_state = (not endpoints_only and complete_orca and runtime == orca_runtime and folder_inventory_ok)
    state_upper_now = min(now, observed_at) if status._dated(now) and status._dated(observed_at) else now

    for node, terminal in by_node.items():
        if not terminal:
            continue
        term_handle = _text(terminal.get('handle'))
        if endpoints_only:
            wid, agent_type = endpoint_panes.get(node) or (None, None)
            incarnation = terminal.get('incarnationId')
            if (not wid or wid != terminal.get('worktreeId')
                    or not _same_supported_agent(agent_type, terminal.get('agentIdentity'))
                    or handle_counts.get(term_handle) != 1
                    or not isinstance(incarnation, str) or incarnation_counts.get(incarnation) != 1
                    or pane_key_counts.get(terminal['tabId'] + ':' + terminal['leafId']) != 1):
                continue
        if term_handle and _is_valid_utf8(term_handle):
            facts[node] = {'handle': term_handle}
        if not endpoints_only:
            term_title = _utf8_line(terminal.get('title'), 120)
            if term_title:
                facts.setdefault(node, {})['terminal_title'] = term_title
        if bind_orca_state and terminal.get('connected') is True:
            raw_inc = terminal.get('incarnationId')
            raw_tab, raw_leaf = terminal.get('tabId'), terminal.get('leafId')
            pane_key = (raw_tab + ':' + raw_leaf) if isinstance(raw_tab, str) and isinstance(raw_leaf, str) else ''
            agent_norm = ce_agents.normalize(terminal.get('agentIdentity'))
            tree = orca_locations.get(terminal.get('worktreePath'))
            if (term_handle and handle_counts.get(term_handle) == 1
                    and isinstance(raw_inc, str) and raw_inc and incarnation_counts.get(raw_inc) == 1
                    and pane_key and pane_counts.get((raw_tab, raw_leaf)) == 1
                    and pane_key_counts.get(pane_key) == 1
                    and agent_norm in ce_agents.AGENTS
                    and tree and type(tree.get('unverifiableTerminalCount')) is int
                    and tree['unverifiableTerminalCount'] == 0):
                activity = status._pane(tree, {'tab': raw_tab, 'leaf': raw_leaf, 'agent': agent_norm})
                if (activity and sum(isinstance(other, dict) and other.get('paneKey') == activity['paneKey']
                                     for other in _list(tree.get('agents'))) == 1):
                    facts.setdefault(node, {})['_observed_live_pane'] = True
                    bound = _orca_activity_state_since(activity, state_upper_now)
                    if bound is not None:
                        facts.setdefault(node, {}).update(state_since=bound[0], _state_since_state=bound[1])
                    observed_role = _tab_role({'tab_title': term_title})
                    if observed_role in ('analyst', 'designer', 'coordinator') or observed_role in _ROSTER_POD_ROLES:
                        facts.setdefault(node, {})['_observed_tab_role'] = observed_role
                    if observed_role in ('analyst', 'designer') or observed_role in _ROSTER_POD_ROLES:
                        # Only the role / route prefix belongs to the tab metadata. Its topic is free text.
                        prefix = re.split(r'\s+[·│|]\s+', term_title, maxsplit=2)[:2]
                        model, effort = _parse_title_route(prefix[1]) if len(prefix) == 2 else ('', '')
                        if model:
                            facts.setdefault(node, {})['_observed_tab_route'] = {
                                'agent': agent_norm, 'model': model, 'effort': effort,
                            }
        output = terminal.get('lastOutputAt')
        if _bounded_dated(output, upper=10**15) and 10**12 <= output <= observed_at * 1000:
            facts.setdefault(node, {}).update(last_output_at=output / 1000, output_observed_at=observed_at)

    fixed = {}
    for role in roles:
        if not isinstance(role, dict) or role.get('state') != 'running':
            continue
        ident = _role_id(role)
        node, term = handles.get(role.get('terminal'), (None, {}))
        if (node and by_node[node] is term and role.get('orca_runtime') == runtime
                and role.get('incarnation') and role['incarnation'] == term.get('incarnationId')
                and role.get('worktree') == term.get('worktreePath') and role.get('branch') == _terminal_branch(term)):
            fixed[ident] = node

    fields = ('handle', 'last_output_at', 'output_observed_at', 'terminal_title')
    for ident, node in fixed.items():
        if found := facts.get(node):
            facts[ident] = {key: found[key] for key in fields if key in found}
    if endpoints_only:
        return facts

    work_by_target, contexts = {}, {}
    operations = _list(data.get('operations'))
    by_operation = {}
    for op in operations:
        if isinstance(op, dict) and isinstance(op.get('id'), str) and op['id']:
            oid = op['id']
            by_operation[oid] = None if oid in by_operation else op
    def target(repository, objective, run):
        return pod_reads.key(repository), objective, run

    by_target = {target(row.repository, row.objective, row.run): row
                 for row in (pod or ()) if not row.problem and row.run}
    for item, _task, _seen, work_id in coordinators:
        work = rows.get(work_id)
        if not work:
            continue
        ident = target(c.OWNER + '/' + item['project'], item['objective'], item['run'])
        objective = by_target.get(ident)
        if (objective and objective.branch and work.get('lane') != 'done'
                and _same_repo_pod_scope(pod, objective, c.OWNER + '/' + item['project'])):
            work_by_target[ident] = (item, work)
    if pod_targets is not None:
        worker_targets = {}
        for ident, (item, work_id) in pod_targets.items():
            work = rows.get(work_id)
            objective = by_target.get(ident)
            if (work and work.get('lane') != 'done' and work.get('run') == item['run']
                    and objective and objective.branch
                    and _same_repo_pod_scope(pod, objective, c.OWNER + '/' + item['project'])):
                worker_targets[ident] = (item, work)
    else:
        worker_targets = dict(work_by_target)
    runs = {run for _, _, run in worker_targets}
    all_entries = _agent_worker_entries(pod, runs, valid_targets=worker_targets)

    # Reserve a bounded share of the existing phase budget for worker fallback and the isolated folder pass
    # so slow coordinator Run-holder lookups or Pod/Git passes cannot starve later proofs within READ_SECONDS.
    # The pre-change 3s folder reserve only applied to full worker batches; charge only the incremental
    # folder reserve over that baseline to the optional coordinator Run-list window so both full-cap and
    # sub-cap Pod worker windows stay intact.
    full_batch_folder_reserve = 2 + status.MIN_READ_SECONDS
    coord_base_folder_reserve = (
        full_batch_folder_reserve if len(all_entries) >= POD_WORKER_SHOW_LIMIT else 0
    )
    folder_workspaces = len({ident['worktree_id'] for _, _, ident in folder_terminals})
    folder_reserve = (
        min(status.READ_SECONDS / 3, 2 * folder_workspaces + status.MIN_READ_SECONDS)
        if folder_terminals else 0
    )
    worker_reserve = status.READ_SECONDS / 2 if all_entries else 0
    coord_reserve = (
        worker_reserve + max(0, folder_reserve - coord_base_folder_reserve)
        if all_entries and folder_terminals else max(worker_reserve, folder_reserve)
    )
    coord_deadline = phase_deadline - coord_reserve
    missing = [item['run'] for item, _task, seen, _work_id in coordinators if not seen.get('holder')]
    run_pages = {} if is_sources and read.refresh_coordinator_titles else None
    if missing and not halted() and (coord_deadline - time.monotonic()) >= status.MIN_READ_SECONDS:
        try:
            if (is_sources and 'agent_run_holders' not in getattr(read, '__dict__', {})
                    and type(read).agent_run_holders is status.Sources.agent_run_holders):
                reads = read._reads()
                reads.runtime = runtime
                reads.deadline = min(reads.deadline, coord_deadline)
                run_holders = {run: reads.run_coordinator(run, run_pages=run_pages) for run in missing}
            else:
                run_holders = read.agent_run_holders(runtime, missing)
        except ReadCleanupUnknown as error:
            mark_halt(error)
            run_holders = {}
        except Exception:
            run_holders = {}
        if halted():
            mark_halt(None)
    else:
        run_holders = {}
    for item, task, seen, work_id in coordinators:
        work = rows.get(work_id)
        holder = seen.get('holder')
        if not work:
            continue
        ident = target(c.OWNER + '/' + item['project'], item['objective'], item['run'])
        objective = by_target.get(ident)
        if holder:
            pane = holder[0]
            node, term = handles.get(pane.get('handle'), (None, {}))
            if holder[1] != runtime or not _same_agent_terminal(pane, term):
                continue
        else:
            node, term = handles.get(run_holders.get(item['run']), (None, {}))
        branch = _terminal_branch(term)
        if (not node or by_node[node] is not term or item['worktree'] != term.get('worktreePath')
                or not objective or not objective.branch or not branch or branch != objective.branch):
            continue
        facts.setdefault(node, {}).update(_agent_issue(work, item['worktree']), assigned_role='coordinator',
                                          agent_title=work['title'], run=item['run'])
        recorded_launch = False
        start = None
        if task is not None:
            try:
                start = _managed_start(dict(item, branch=branch), task, operations)
            except Exception:
                start = None
        elif absent_work_targets is not None and ident in absent_work_targets:
            try:
                start = _managed_start_from_operations(dict(item, branch=branch), term, operations)
            except Exception:
                start = None
        if (start and start['terminal'] == term['handle'] and start['incarnation'] == term['incarnationId']
                and _same_supported_agent(start['agent'], term.get('agentIdentity'))):
            try:
                launch = status._dict(status._dict(by_operation.get(start['start_operation'])).get('pod'))
                routes = status._dict(launch.get('route'))
                eff = _typed_route(routes.get('effective'))
                req = _typed_route(routes.get('requested'))
                recorded_launch = True
                if eff and _same_supported_agent(eff['agent'], start['agent']):
                    facts[node].update(model=eff['model'], effort=eff['effort'],
                                       model_source='OS launch record', effective_route=eff)
                    if req is not None:
                        facts[node]['requested_route'] = req
                else:
                    facts[node].update(model='', effort='',
                                       model_source='no launch observed' if req is not None else 'no launch record',
                                       effective_route=None)
                    if req is not None:
                        facts[node]['requested_route'] = req
            except Exception:
                recorded_launch = False
        if not recorded_launch:
            if halted():
                facts[node].update(model='', effort='', model_source='')
            else:
                direct, _tree = _direct_coordinator_route(data, term, objective=item['objective'])
                if direct is not None:
                    facts[node].update(model=direct['model'], effort=direct['effort'],
                                       model_source='launcher receipt', effective_route=direct)
                else:
                    facts[node].update(model='', effort='', model_source='no launch record')
        route = facts[node].get('effective_route')
        if (route and work.get('holder') and not work.get('holder_route_source')
                and _same_supported_agent(work.get('holder_route'), route['agent'])):
            work.update(holder_route=' / '.join(route[key] for key in ('agent', 'model', 'effort')),
                        holder_route_source=facts[node]['model_source'], route_gap='')
        report = status._dict((reports or {}).get(item['id']))
        at, state = report.get('updated_at'), report.get('state')
        if (report.get('item') == dict(item, terminal=term['handle'], incarnation=term['incarnationId'])
                and state in AGENT_STATES and status._dated(at) and at <= now):
            facts[node]['reported_status'] = {'state': state, 'note': _report_text(report).get('reason', ''), 'at': at}

    direct_coordinators = {}
    for node, term in by_node.items():
        if halted() or remaining_budget() < status.MIN_READ_SECONDS:
            break
        if (not term or handles.get(term.get('handle'), (None,))[0] != node
                or facts.get(node, {}).get('assigned_role') or not _text(term.get('title')).startswith('Coordinator')):
            continue
        direct, tree = _direct_coordinator_route(data, term)
        if direct is not None:
            facts.setdefault(node, {}).update(model=direct['model'], effort=direct['effort'],
                                              model_source='launcher receipt', effective_route=direct)
            pane = term['tabId'], term['leafId']
            pane_key = ':'.join(pane)
            if (handle_counts.get(term.get('handle')) == 1
                    and incarnation_counts.get(term.get('incarnationId')) == 1
                    and pane_counts.get(pane) == 1 and pane_key_counts.get(pane_key) == 1):
                matches = [agent for agent in _list(tree.get('agents'))
                           if isinstance(agent, dict) and agent.get('paneKey') == pane_key]
                if len(matches) == 1 and _same_supported_agent(direct['agent'], matches[0].get('agentType')):
                    direct_coordinators[node] = tree

    workers, assignments, assignment_unavailable, assignment_unavailable_ids = {}, {}, set(), {}
    reserved_nodes = set(fixed.values()) | direct_coordinators.keys()
    worker_handles = {
        handle: (node, term) for handle, (node, term) in handles.items()
        if folder_inventory_ok and by_node[node] is term and handle_counts[handle] == 1
        and incarnation_counts.get(_text(term.get('incarnationId'))) == 1
        and pane_key_counts[term['tabId'] + ':' + term['leafId']] == 1
    }
    roster_doc = _get_roster_doc() if all_entries else None
    local_worktrees = _local_worktree_paths(data, runtime)
    helper_inventory = _helper_inventory(data, local_worktrees)
    roster_live_rows, roster_proved_raw, roster_complete = _roster_worker_index(roster_doc, worker_handles, by_node)
    roster_nodes = {
        key: node for key, entry in roster_proved_raw.items()
        if (node := _roster_worker_node(entry, runtime, key, worker_handles, by_node, local_worktrees)) is not None
    }
    proved_nodes = {key: roster_nodes[key] for objective, _assignment, task, dispatch in all_entries
                    if (key := (objective.run, task, dispatch)) in roster_nodes
                    and (by_node[roster_nodes[key]]['worktreePath'] != objective.worktree
                         or _terminal_branch(by_node[roster_nodes[key]]) == objective.branch)}
    roster_live_keys = set(roster_live_rows) if roster_doc is not None else set()
    live_keys = set(proved_nodes) if roster_doc is not None else None
    roster_rows = _list(status._dict(roster_doc).get('agents'))
    roster_proofs = status._dict(status._dict(roster_doc).get('dispatch_proofs'))

    def helper_route(node, key, result, *, anchor, anchor_terminal=None, assignment=None):
        term = by_node[node]
        if worker_handles.get(term.get('handle')) != (node, term):
            return None
        if result is None:
            if assignment is None or roster_nodes.get(key) != node or key not in roster_live_rows:
                return None
            idx, row = roster_live_rows[key]
            if idx not in roster_proofs and str(idx) not in roster_proofs:
                return None
            placement = row.get('observed_placement')
            if not isinstance(placement, dict):
                return None
            result = {'worker': {'startOptions': placement}}
        route = _verified_helper_route(helper_inventory, term, result, anchor=anchor,
                                       anchor_terminal=anchor_terminal, assignment=assignment)
        if not route:
            return None
        for idx, row in enumerate(roster_rows):
            if not isinstance(row, dict) or row.get('kind') == 'service':
                continue
            if _text(row.get('state')).lower() in _ROSTER_INACTIVE_STATES:
                continue
            if row.get('handle') != term['handle'] and row.get('task_id') != key[1] and row.get('dispatch_id') != key[2]:
                continue
            if (idx, row) != roster_live_rows.get(key) or row.get('handle') != term['handle']:
                return None
            claim = row.get('observed_launch')
            if idx in roster_proofs or str(idx) in roster_proofs:
                if (roster_nodes.get(key) != node or not _launch_claim_agrees(claim, route)
                        or (assignment is not None and row.get('dispatch_owner') == 'native')):
                    return None
            elif claim is not None or row.get('dispatch_owner') is not None:
                return None
        return route

    batch = _agent_worker_batch(pod, runs, now, None, valid_targets=worker_targets,
                                live_keys=live_keys, roster_complete=roster_complete,
                                entries=all_entries, roster_live_keys=roster_live_keys)
    if folder_terminals:
        rem_phase = phase_deadline - time.monotonic()
        if batch:
            batch_base_folder_reserve = (
                full_batch_folder_reserve if len(batch) == POD_WORKER_SHOW_LIMIT else 0
            )
            if rem_phase > batch_base_folder_reserve + status.MIN_READ_SECONDS:
                # Preserve the prior Pod worker window (worker_reserve - batch_base_folder_reserve) while leaving
                # up to folder_reserve for the isolated folder pass strictly after all Git passes.
                pod_floor = worker_reserve - batch_base_folder_reserve
                applied_folder_reserve = min(
                    folder_reserve, max(batch_base_folder_reserve, rem_phase - pod_floor)
                )
                work_deadline = phase_deadline - applied_folder_reserve
        elif rem_phase > folder_reserve + status.MIN_READ_SECONDS:
            work_deadline = phase_deadline - folder_reserve
    batch_keys = {(objective.run, task, dispatch) for objective, _assignment, task, dispatch in batch}
    proved_entries = [entry for entry in all_entries if (entry[0].run, entry[2], entry[3]) in proved_nodes]
    rotated_proved = _rotate_items(proved_entries, now, preferred=5)
    overflow_live = [entry for entry in rotated_proved
                     if (entry[0].run, entry[2], entry[3]) not in batch_keys]
    total_live = sum(1 for entry in all_entries if (entry[0].run, entry[2], entry[3]) in roster_live_keys)
    verified_live = 0
    probed_entries = 0
    worker_reads = 0
    pod_worker_nodes = set()
    pod_worker_live = {}
    assignment_objectives = 0
    budget_exhausted = False

    use_bounded_worker = (
        is_sources and 'agent_worker' not in getattr(read, '__dict__', {})
        and type(read).agent_worker is status.Sources.agent_worker
    )

    def _apply_pod_worker(objective, assignment, task, dispatch, *, use_roster):
        nonlocal total_live, verified_live, probed_entries, worker_reads, assignment_objectives, budget_exhausted
        ident = target(objective.repository, objective.objective, objective.run)
        if ident not in worker_targets:
            return
        item, work = worker_targets[ident]
        entry_key = (objective.run, task, dispatch)
        node = None
        result = None
        if use_roster:
            node = proved_nodes.get(entry_key)
            if not node:
                return
        else:
            if halted():
                return
            rem = remaining_budget()
            if rem < status.MIN_READ_SECONDS:
                budget_exhausted = True
                return
            worker_reads += 1
            try:
                reply = (read.agent_worker(dispatch, timeout=min(2, rem), deadline=work_deadline)
                         if use_bounded_worker else read.agent_worker(dispatch))
                detail = _worker_agent_facts(reply, runtime, objective, task, dispatch, handles)
            except ReadCleanupUnknown as error:
                mark_halt(error)
                return
            except Exception:
                return
            if halted():
                mark_halt(None)
                return
            probed_entries += 1
            if not detail:
                return
            node = detail[0]
            result = status._dict(reply.get('result'))
        if by_node.get(node) is None or node in reserved_nodes or facts.get(node, {}).get('assigned_role'):
            if use_roster:
                probed_entries += 1
            return
        is_live = entry_key in proved_nodes or entry_key in roster_live_keys
        if node in pod_worker_nodes:
            prev_live = pod_worker_live.get(node, False)
            if prev_live and not is_live:
                return
            if prev_live == is_live:
                workers[node] = None
                return
        if ident not in assignments:
            if halted():
                return
            rem = remaining_budget()
            if rem < status.MIN_READ_SECONDS or assignment_objectives >= POD_OBJECTIVE_READ_LIMIT:
                budget_exhausted = True
                assignments[ident] = {}
                assignment_unavailable.add(ident)
            else:
                assignment_objectives += 1
                try:
                    raw_loaded = read.agent_assignment_roles(objective, item['project'])
                    if isinstance(raw_loaded, status._PodAssignmentRoles):
                        loaded = dict(raw_loaded)
                        read_ok = raw_loaded.read_ok
                        partial_unavail = pod_reads.unavailable_assignments_from_reason(raw_loaded.read_reason)
                    elif isinstance(raw_loaded, dict):
                        loaded = raw_loaded
                        read_ok = bool(loaded) or not objective.unaccepted
                        partial_unavail = frozenset()
                    else:
                        loaded = {}
                        read_ok = False
                        partial_unavail = frozenset()
                    assignments[ident] = loaded
                    if not read_ok:
                        assignment_unavailable.add(ident)
                    elif partial_unavail:
                        assignment_unavailable_ids[ident] = partial_unavail
                except ReadCleanupUnknown as error:
                    mark_halt(error)
                    return
                except Exception:
                    assignments[ident] = {}
                    assignment_unavailable.add(ident)
                if halted():
                    mark_halt(None)
                    return
                if remaining_budget() < 0:
                    budget_exhausted = True
                    assignments[ident] = {}
                    assignment_unavailable.add(ident)
        unavailable = ident in assignment_unavailable or assignment in assignment_unavailable_ids.get(ident, ())
        known = status._dict(assignments[ident].get(assignment))
        if not unavailable and (known.get('task'), known.get('dispatch')) != (task, dispatch):
            if use_roster:
                probed_entries += 1
            if entry_key in roster_live_keys:
                total_live = max(0, total_live - 1)
            if node in facts:
                for stale_key in _WORKER_ATTRIBUTION_KEYS:
                    facts[node].pop(stale_key, None)
            return
        if unavailable:
            if gaps is not None and 'Pod assignment records: some objective reads unavailable' not in gaps:
                gaps.append('Pod assignment records: some objective reads unavailable')
            pod_worker_nodes.add(node)
            pod_worker_live[node] = is_live
            workers[node] = dict(_agent_issue(work, item['worktree']),
                                 model='', effort='', model_source='no launch observed', effective_route=None)
            return
        if use_roster:
            probed_entries += 1
        values = dict(_agent_issue(work, item['worktree']), assigned_role=known['role'], agent_title=known['title'])
        term_agent = by_node[node].get('agentIdentity')
        values.update(reviewer_route(term_agent, known['role'], known['title'],
                                     known.get('reviewer_exception')))
        if known.get('assignment_record') is True:
            raw_eff = known.get('effective_route')
            pod_req = known.get('requested_route')
            route = (helper_route(node, entry_key, result, anchor=(objective.worktree, objective.branch),
                                  assignment=raw_eff) if isinstance(raw_eff, dict) else None)
            if route:
                values.update(model=route['model'], effort=route['effort'], model_source='Pod launch record',
                              effective_route=dict(raw_eff, **route), route_dispatch_id=dispatch)
                if 'route_skips' in known:
                    values['route_skips'] = known['route_skips']
            else:
                values.update(model='', effort='', model_source='no launch observed', effective_route=None)
            if pod_req is not None:
                values['requested_route'] = pod_req
            dispatched_at = known.get('dispatched_at')
            if _bounded_dated(dispatched_at, upper=10**11) and dispatched_at <= now:
                values['running_seconds'] = int(now - dispatched_at)
        elif known.get('assignment_record_invalid'):
            values.update(model='', effort='', model_source='no launch observed', effective_route=None)
        else:
            values.update(model='', effort='', model_source='no launch record', effective_route=None)
        pod_worker_nodes.add(node)
        pod_worker_live[node] = is_live
        workers[node] = values
        if entry_key in roster_live_keys:
            verified_live += 1

    for objective, assignment, task, dispatch in batch:
        if halted():
            break
        _apply_pod_worker(objective, assignment, task, dispatch, use_roster=False)
    for objective, assignment, task, dispatch in overflow_live:
        if halted():
            break
        _apply_pod_worker(objective, assignment, task, dispatch, use_roster=True)
    if gaps is not None:
        if overflow_live:
            gaps.append(f'Pod helper placement: {len(overflow_live)} live without a worker-show read')
        if roster_complete and worker_reads + len(overflow_live) < len(all_entries):
            gaps.append(f'Pod helper coverage: reading {worker_reads} of {len(all_entries)} worker placements this snapshot')
        if budget_exhausted and 'Pod assignment records: some objective reads unavailable' not in gaps:
            gaps.append('Pod assignment records: some objective reads unavailable')
        if roster_doc is None:
            if probed_entries < len(all_entries):
                gap = f'Agent assignment coverage: reading {probed_entries} of {len(all_entries)} this snapshot'
                if gap not in gaps:
                    gaps.append(gap)
        else:
            if not roster_complete and probed_entries < len(all_entries):
                gap = f'Agent assignment coverage: reading {probed_entries} of {len(all_entries)} this snapshot'
                if gap not in gaps:
                    gaps.append(gap)
            if total_live > 0 and verified_live < total_live:
                gap = f'Agent assignment coverage: reading {verified_live} of {total_live} live assignments this snapshot'
                if gap not in gaps:
                    gaps.append(gap)
    for node, values in workers.items():
        if values is not None:
            facts.setdefault(node, {}).update(values)
    analyst_worktrees = set()
    designer_state = {'canonical': set(), 'cache': {}, 'reads': [0]}
    git_adoption_reads = [0]
    adopted = _analyst_agent_facts(read, data, roles, by_node, contexts, facts, runtime,
                                   is_halted=halted, on_cleanup_unknown=mark_halt,
                                   analyst_worktrees=analyst_worktrees, designer_state=designer_state,
                                   adoption_reads_counter=git_adoption_reads,
                                   remaining_budget=remaining_budget,
                                   deadline=work_deadline)
    if not halted():
        _analyst_designer_facts(data, by_node, facts, adopted, designer_state=designer_state,
                                runtime=runtime, worker_handles=worker_handles, get_roster=_get_roster_doc)
    if getattr(read, 'agent_analyst_workers', None) and not halted():
        pod_runs = {row.run for row in (pod or ()) if not row.problem}
        pod_tasks = {task for row in (pod or ()) if not row.problem for _, task, _ in row.unaccepted}
        pod_dispatches = {dispatch for row in (pod or ()) if not row.problem for _, _, dispatch in row.unaccepted}
        pod_unresolved = pod is None or any(row.problem for row in pod)

        def analyst_route(node, key, result, terminal):
            run, task, dispatch = key
            if pod_unresolved or run in pod_runs or task in pod_tasks or dispatch in pod_dispatches:
                return None
            return helper_route(node, key, result, anchor=(terminal['worktreePath'], _terminal_branch(terminal)),
                                anchor_terminal=terminal)

        try:
            _analyst_worker_facts(read, by_node, worker_handles, facts, runtime, now, adopted,
                                  route_for=analyst_route, reserved=reserved_nodes | pod_worker_nodes,
                                  deadline=work_deadline if is_sources else None)
        except ReadCleanupUnknown as error:
            mark_halt(error)
        except Exception as error:
            if gaps is not None:
                gaps.append('Analyst workers unavailable: ' + type(error).__name__)
        if halted():
            mark_halt(None)
    if not halted():
        _analyst_unbound_worktree_seats(by_node, facts, analyst_worktrees)
    # Strictly after every established Git pass completes, run the isolated folder pass with leftover budget/slots.
    _emit_folder_pass(git_adoption_reads=git_adoption_reads[0], git_designer_reads=designer_state['reads'][0])
    registered = getattr(getattr(read, 'admin', None), 'registered', ()) or ()
    fixed_nodes = set(fixed.values())
    for node, tree in direct_coordinators.items():
        row = facts[node]
        if node not in fixed_nodes and not row.get('assigned_role'):
            if title := _direct_coordinator_title(tree, registered):
                row.update(assigned_role='coordinator', agent_title=title, _direct_coordinator=True)
    if is_sources and read.refresh_coordinator_titles and pod is not None and ps_runtime_ok and not halted():
        from ce_admin_fam_pod import RUN_PAGES
        from ce_work.live_feed import worktree_project

        title_reads = read._reads(board={'gaps': gaps if gaps is not None else []})
        title_reads.runtime = runtime
        title_reads.deadline = min(title_reads.deadline, phase_deadline)
        tab_counts = {}
        for pane in terminals:
            tab = pane.get('tabId') if isinstance(pane, dict) else None
            if isinstance(tab, str):
                tab_counts[tab] = tab_counts.get(tab, 0) + 1
        verified = {node: pane for node, pane in by_node.items()
                    if pane and pane.get('handle') and handle_counts.get(pane['handle']) == 1
                    and pane.get('incarnationId') and incarnation_counts.get(pane['incarnationId']) == 1
                    and tab_counts.get(pane['tabId']) == 1
                    and node not in fixed_nodes and node not in workers}
        open_runs = {objective.run for objective in pod if not objective.problem and objective.run}
        # Only historical pages can be reused. A holder for any listed objective must come from
        # a fresh page, even if the earlier page had no live pane for that Run.
        run_pages = {cursor: page for cursor, page in run_pages.items()
                     if open_runs.isdisjoint(row['id'] for row in page['result']['runs'])}
        _coordinator_objective_facts(
            verified, pod, rows, facts,
            lambda run: title_reads.run_coordinator(run, pages=RUN_PAGES, run_pages=run_pages),
            read.coordinator_objective_context,
            lambda path: worktree_project(path, registered),
            lambda project, pane, title: read.rename_coordinator_tab(project, pane, title, runtime, title_reads),
        )
        if halted():
            mark_halt(None)
    return facts


DESIGNER_READ_LIMIT = 64


def _designer_stored_route(record, terminal):
    from ce_coordinator_launch import valid_analyst_route

    if not isinstance(record, dict) or record.get('source') != 'launched':
        return None
    raw = record.get('route')
    if not isinstance(raw, str):
        return None
    parts = [part.strip() for part in raw.strip().split('/')]
    if len(parts) != 3 or not all(parts):
        return None
    typed = _typed_route({'agent': parts[0], 'model': parts[1], 'effort': parts[2]})
    if (typed is None or not valid_analyst_route(typed)
            or not _same_supported_agent(typed['agent'], terminal.get('agentIdentity'))):
        return None
    return typed


def _designer_worktree_index(data, by_node):
    child_worktree_ids = {}
    for wt in _list(status._dict(data.get('orca')).get('worktrees')):
        if (isinstance(wt, dict) and wt.get('hostId') == 'local' and wt.get('isMainWorktree') is False
                and isinstance(wt.get('worktreeId'), str) and wt['worktreeId']
                and isinstance(wt.get('parentWorktreeId'), str) and wt['parentWorktreeId']):
            child_worktree_ids.setdefault(wt['parentWorktreeId'], set()).add(wt['worktreeId'])
    by_worktree_id = {}
    for node, terminal in sorted(by_node.items()):
        if terminal is not None and isinstance(wid := terminal.get('worktreeId'), str) and wid:
            by_worktree_id.setdefault(wid, []).append((node, terminal))
    return child_worktree_ids, by_worktree_id


def _designer_candidates_for_worktree(worktree_id, child_worktree_ids, by_worktree_id):
    out = list(by_worktree_id.get(worktree_id, ()))
    for child_wid in sorted(child_worktree_ids.get(worktree_id, ())):
        out.extend(by_worktree_id.get(child_wid, ()))
    return out


def _read_validated_designer(data, d_node, d_term, a_node, a_term, designer_state):
    from ce_coordinator_launch import designer_workspace, direct_worktree, read_designer_launch

    if (d_node == a_node or d_term is None or a_term is None
            or not isinstance(d_term.get('agentIdentity'), str) or not d_term['agentIdentity']):
        return None, False
    try:
        direct_worktree(d_term['worktreePath'])
    except ValueError:
        return None, False
    d_tree, d_placement, d_topology = designer_workspace(
        d_term, a_term, data['orca'], allow_same_worktree=True,
    )
    if (d_placement is None or d_tree is None
            or d_tree.get('unverifiableTerminalCount') not in (None, 0)):
        return None, False
    cache = designer_state['cache']
    key = (d_node, a_node)
    if key in cache:
        return cache[key], False
    reads = designer_state['reads']
    if reads[0] >= DESIGNER_READ_LIMIT:
        return None, True
    reads[0] += 1
    rec = read_designer_launch(d_term, d_placement, a_term)
    if rec is None or rec.get('topology') != d_topology:
        cache[key] = None
        return None, False
    cache[key] = rec
    return rec, False


def _analyst_agent_facts(read, data, roles, by_node, contexts, facts, runtime, *,
                         is_halted=None, on_cleanup_unknown=None, analyst_worktrees=None,
                         designer_state=None, adoption_reads_counter=None, remaining_budget=None,
                         deadline=None):
    from ce_coordinator_launch import (
        ANALYST_LABEL, HANDLE, Refused as LaunchRefused, analyst_parent,
        analyst_terminal_binding, analyst_workspace, analyst_workspace_topic, direct_worktree,
        read_analyst_launch,
    )
    from ce_hermes_broker import ReadCleanupUnknown, Refusal as ObserveRefusal

    if designer_state is None:
        designer_state = {'canonical': set(), 'cache': {}, 'reads': [0]}
    if remaining_budget is None and deadline is not None:
        remaining_budget = lambda: deadline - time.monotonic()
    use_bounded_run = (
        isinstance(read, status.Sources) and 'agent_analyst_run' not in getattr(read, '__dict__', {})
        and type(read).agent_analyst_run is status.Sources.agent_analyst_run
    )

    roots = {}
    for role in roles:
        if (isinstance(role, dict) and role.get('state') == 'running' and role.get('role') in ('director', 'lead')
                and isinstance(path := role.get('worktree'), str)):
            roots[path] = None if path in roots else role
    adopted = {}
    adoption_reads = 0
    launch_analyst_worktrees = set()
    identified_worktrees = set()
    launch_rejected_nodes = set()

    child_worktree_ids, by_worktree_id = _designer_worktree_index(data, by_node)
    for node, terminal in by_node.items():
        if terminal is None or facts.get(node, {}).get('assigned_role'):
            continue
        worktree = terminal['worktreePath']
        try:
            direct_worktree(worktree)
        except ValueError:
            continue
        launch = None
        for dispatcher in ('director', 'lead'):
            expected = analyst_parent(dispatcher, worktree)
            root = roots.get(expected['worktree'])
            if root is None or any(root.get(key) != expected[key] for key in ('role', 'project')):
                continue
            tree, placement = analyst_workspace(terminal, data['orca'], expected['worktree'])
            if placement is not None:
                observed = read_analyst_launch(terminal, placement, _role_id(root))
                if observed and observed.get('dispatcher_role', 'director') == dispatcher:
                    launch = observed
                    break
        if not launch:
            continue
        if 'run' in launch:
            if is_halted and is_halted():
                launch_rejected_nodes.add(node)
                continue
            current = getattr(read, 'agent_analyst_run', None)
            if current is None or adoption_reads >= 8:
                launch_rejected_nodes.add(node)
                continue
            rem = remaining_budget() if remaining_budget is not None else None
            if rem is not None and rem < status.MIN_READ_SECONDS:
                launch_rejected_nodes.add(node)
                continue
            adoption_reads += 1
            expected = launch['run'], launch['run_generation']
            try:
                observed_run = (
                    current(runtime, terminal['handle'], timeout=min(2, rem),
                            **({'deadline': deadline} if deadline is not None else {}))
                    if use_bounded_run and rem is not None else current(runtime, terminal['handle'])
                )
                if observed_run != expected:
                    launch_rejected_nodes.add(node)
                    continue
            except ReadCleanupUnknown as error:
                if on_cleanup_unknown is not None:
                    on_cleanup_unknown(error)
                launch_rejected_nodes.add(node)
                continue
            except (OSError, RuntimeError, ValueError, TimeoutError, ObserveRefusal):
                launch_rejected_nodes.add(node)
                continue
            if is_halted and is_halted():
                if on_cleanup_unknown is not None:
                    on_cleanup_unknown(None)
                launch_rejected_nodes.add(node)
                continue
            adopted[node] = expected
        route = launch['route']
        requested = launch.get('requested_route', route)
        resumed = 'resume_session' in launch
        unconfirmed = resumed and route['model'] is None
        shown = requested if unconfirmed else route
        typed_shown = _typed_route(shown)
        row = dict(assigned_role='analyst', analyst_parent=launch['parent'],
                   topic=launch['topic'], agent_title=ANALYST_LABEL + launch['topic'],
                   dispatcher_role=launch.get('dispatcher_role', 'director'),
                   analyst_requested_route=requested,
                   **_analyst_progress(worktree, launch.get('evidence_dir')))
        if typed_shown and _same_supported_agent(typed_shown['agent'], terminal.get('agentIdentity')):
            row.update(model=typed_shown['model'], effort=typed_shown['effort'],
                       model_source='OS resumed route unconfirmed' if unconfirmed else 'OS launch record')
            if not unconfirmed:
                row['effective_route'] = typed_shown
        else:
            row.update(model='', effort='', model_source='no launch record')
        facts.setdefault(node, {}).update(row)
        designer_state['canonical'].add(node)
        if resumed:
            facts[node]['analyst_resumed'] = True
        launch_analyst_worktrees.add(worktree)
        identified_worktrees.add(worktree)

    by_worktree = {}
    for node, terminal in by_node.items():
        if terminal is not None:
            by_worktree.setdefault(terminal['worktreePath'], []).append((node, terminal))

    def valid_seat(terminal):
        try:
            binding = analyst_terminal_binding(terminal)
        except LaunchRefused:
            return False
        return bool(HANDLE.fullmatch(binding['handle']) and isinstance(terminal.get('agentIdentity'), str)
                    and terminal['agentIdentity'])

    for worktree, entries in sorted(by_worktree.items()):
        if (worktree in launch_analyst_worktrees
                or any(node in launch_rejected_nodes or facts.get(node, {}).get('assigned_role')
                       for node, _ in entries)):
            continue
        try:
            direct_worktree(worktree)
        except ValueError:
            continue
        if not all(valid_seat(terminal) for _, terminal in entries):
            continue
        ordered_entries = sorted(entries, key=lambda pair: (pair[1]['handle'], pair[0]))
        first_terminal = ordered_entries[0][1]
        matches = []
        for dispatcher in ('director', 'lead'):
            expected = analyst_parent(dispatcher, worktree)
            root = roots.get(expected['worktree'])
            if root is None or any(root.get(key) != expected[key] for key in ('role', 'project')):
                continue
            tree, placement = analyst_workspace(first_terminal, data['orca'], expected['worktree'])
            topic = analyst_workspace_topic(tree)
            if (placement is not None and topic is not None
                    and tree.get('unverifiableTerminalCount') in (None, 0)
                    and all(terminal.get('worktreeId') == tree['worktreeId'] for _, terminal in ordered_entries)):
                matches.append((dispatcher, root, tree, topic))
        if len(matches) != 1:
            continue
        dispatcher, root, tree, topic = matches[0]
        if len(ordered_entries) == 1 and len(_list(tree.get('agents'))) <= 1:
            selected_node, _ = ordered_entries[0]
            row = dict(assigned_role='analyst', analyst_parent=_role_id(root),
                       topic=topic, agent_title=ANALYST_LABEL + topic,
                       dispatcher_role=dispatcher, model='', effort='', model_source='no launch record',
                       **_analyst_progress(worktree))
            if dispatcher == 'lead':
                row['project'] = root['project']
            facts.setdefault(selected_node, {}).update(row)
            identified_worktrees.add(worktree)
            continue
        if is_halted and is_halted():
            continue
        current = getattr(read, 'agent_analyst_run', None)
        if current is None or adoption_reads + len(ordered_entries) > 8:
            continue
        matched = []
        aborted = False
        for node, terminal in ordered_entries:
            if is_halted and is_halted():
                aborted = True
                break
            rem = remaining_budget() if remaining_budget is not None else None
            if rem is not None and rem < status.MIN_READ_SECONDS:
                aborted = True
                break
            adoption_reads += 1
            try:
                binding = (
                    current(runtime, terminal['handle'], topic=topic, timeout=min(2, rem),
                            **({'deadline': deadline} if deadline is not None else {}))
                    if use_bounded_run and rem is not None
                    else current(runtime, terminal['handle'], topic=topic)
                )
            except ReadCleanupUnknown as error:
                if on_cleanup_unknown is not None:
                    on_cleanup_unknown(error)
                aborted = True
                break
            except (OSError, RuntimeError, ValueError, TimeoutError, ObserveRefusal):
                aborted = True
                break
            if is_halted and is_halted():
                if on_cleanup_unknown is not None:
                    on_cleanup_unknown(None)
                aborted = True
                break
            if binding is not None:
                matched.append((node, binding))
        if aborted or len(matched) > 1:
            continue
        if len(matched) == 1:
            selected_node, selected_run = matched[0]
            adopted[selected_node] = selected_run
            row = dict(assigned_role='analyst', analyst_parent=_role_id(root),
                       topic=topic, agent_title=ANALYST_LABEL + topic,
                       dispatcher_role=dispatcher, model='', effort='', model_source='no launch record',
                       **_analyst_progress(worktree))
            if dispatcher == 'lead':
                row['project'] = root['project']
            facts.setdefault(selected_node, {}).update(row)
            identified_worktrees.add(worktree)
            continue
        # Multiple live panes with no exact Run coordinator match (for example a stale coordinator_handle):
        # a unique non-conflicting validated director_legacy Designer record may attest and seat its Analyst
        # terminal without treating attestation as proof of Run ownership; otherwise emit one neutral card.
        candidates = _designer_candidates_for_worktree(tree['worktreeId'], child_worktree_ids, by_worktree_id)
        attested = []
        budget_hit = False
        for d_node, d_term in candidates:
            if facts.get(d_node, {}).get('assigned_role'):
                continue
            for a_node, a_term in ordered_entries:
                rec, limited = _read_validated_designer(data, d_node, d_term, a_node, a_term, designer_state)
                if limited:
                    budget_hit = True
                    break
                if rec is not None:
                    attested.append((d_node, a_node, rec))
            if budget_hit:
                break
        if (not budget_hit and len(attested) == 1
                and attested[0][2].get('source') == 'legacy_bind'
                and attested[0][2].get('analyst_attestation') == 'director_legacy'
                and 'parent_run' not in attested[0][2]):
            selected_node = attested[0][1]
            row = dict(assigned_role='analyst', analyst_parent=_role_id(root),
                       topic=topic, agent_title=ANALYST_LABEL + topic,
                       dispatcher_role=dispatcher, model='', effort='', model_source='no launch record',
                       **_analyst_progress(worktree))
            if dispatcher == 'lead':
                row['project'] = root['project']
            facts.setdefault(selected_node, {}).update(row)
            identified_worktrees.add(worktree)
            continue
        wt_node = _analyst_worktree_id(worktree)
        facts[wt_node] = dict(
            synthetic_agent=True,
            worktree_backed=True,
            id=wt_node,
            who='agent',
            project=root['project'] if dispatcher == 'lead' else _utf8_line(tree.get('repo'), 100),
            where=ANALYST_LABEL + topic,
            path=_where(worktree),
            agent='',
            model='',
            effort='',
            state='',
            source='Orca worktree record',
            tab_title='',
            handle='',
            run='',
            assigned_role='analyst',
            analyst_parent=_role_id(root),
            topic=topic,
            agent_title=ANALYST_LABEL + topic,
            dispatcher_role=dispatcher,
            model_source='no launch record',
            **_analyst_progress(worktree),
        )
        identified_worktrees.add(worktree)

    if adoption_reads_counter is not None:
        adoption_reads_counter[0] = adoption_reads
    if analyst_worktrees is not None:
        analyst_worktrees.update(identified_worktrees)
    return adopted


_CLAUDE_RESUME_VALUE_FLAGS = frozenset({'--plugin-dir', '--effort', '--resume'})
_CLAUDE_FORBIDDEN_PLAIN_FLAGS = frozenset({'--resume', '-r', '--fork-session', '--continue', '-c', '--session-id'})
_TITLE_EFFORT_ALIASES = {'med': 'medium', 'min': 'minimal'}


def _is_plain_live_claude_argv(argv):
    """True for a live foreground `claude` invocation without `--resume` or `--fork-session`."""
    if (not isinstance(argv, list) or not 1 <= len(argv) <= 16
            or any(not isinstance(a, str) or not a or '\0' in a or len(a) > 16384 for a in argv)
            or Path(argv[0]).name != 'claude'):
        return False
    for word in argv[1:]:
        if word.partition('=')[0] in _CLAUDE_FORBIDDEN_PLAIN_FLAGS:
            return False
    return True


def _folder_ps_states(data, runtime):
    """Index unique local `(worktreeId, paneKey) -> (state, agent_type, address)` for folder workspaces."""
    inventory = status._dict(data.get('orca')) if isinstance(data, dict) else {}
    if not runtime or inventory.get('runtime') != runtime:
        return {}
    trees = inventory.get('worktrees')
    if not isinstance(trees, list):
        return {}
    states, counts = {}, {}
    for tree in trees:
        if not isinstance(tree, dict) or tree.get('hostId') != 'local':
            continue
        wid = tree.get('worktreeId')
        if not isinstance(wid, str) or not wid:
            continue
        unverifiable = tree.get('unverifiableTerminalCount')
        if unverifiable is not None and (type(unverifiable) is not int or unverifiable != 0):
            continue
        for agent in _list(tree.get('agents')):
            if not isinstance(agent, dict):
                continue
            pk = agent.get('paneKey')
            if not isinstance(pk, str) or not pk:
                continue
            key = (wid, pk)
            counts[key] = counts.get(key, 0) + 1
            st_val = _folder_text(agent.get('state'), 40)
            if st_val not in TAB_STATUS:
                continue
            raw_agent_type = agent.get('agentType')
            if raw_agent_type is not None:
                if not isinstance(raw_agent_type, str) or not _is_valid_utf8(raw_agent_type):
                    continue
                ps_agent_type = raw_agent_type.strip()
            else:
                ps_agent_type = ''
            raw_addr = agent.get('address')
            if raw_addr is not None:
                if not isinstance(raw_addr, str) or not _is_valid_utf8(raw_addr):
                    continue
                ps_addr = raw_addr.strip()
            else:
                ps_addr = ''
            states[key] = (st_val, ps_agent_type, ps_addr)
    return {key: val for key, val in states.items() if counts.get(key) == 1}


def _validated_folder_ps_state(folder_ps_states, ident, terminal=None):
    """Return validated live PS state for a folder terminal, rejecting conflicting agentType or address."""
    if not isinstance(folder_ps_states, dict) or not isinstance(ident, dict):
        return None
    entry = folder_ps_states.get((ident.get('worktree_id'), ident.get('pane_key')))
    if entry is None:
        return None
    if isinstance(entry, str):
        return entry if entry in TAB_STATUS else None
    if not isinstance(entry, tuple) or len(entry) != 3:
        return None
    ps_state, ps_agent_type, ps_addr = entry
    if ps_state not in TAB_STATUS:
        return None
    provider = ident.get('provider') or (terminal.get('agentIdentity') if isinstance(terminal, dict) else '')
    if ps_agent_type and not _same_supported_agent(ps_agent_type, provider):
        return None
    handle = ident.get('handle') or (terminal.get('handle') if isinstance(terminal, dict) else '')
    if ps_addr and (not handle or ps_addr != handle):
        return None
    return ps_state


def _parse_title_route(title):
    """Extract `(model, effort)` from a `model/effort` segment in a folder Analyst tab title."""
    text = _folder_text(title, 120)
    if not text:
        return '', ''
    for seg in re.split(r'\s*[·│|]\s*', text):
        part = seg.strip()
        if _TAB_ROUTE_SEGMENT.fullmatch(part):
            model, effort = part.split('/', 1)
            eff = effort.lower()
            return model, _TITLE_EFFORT_ALIASES.get(eff, eff)
    return '', ''


def _parse_resumed_claude_session(argv):
    """Strictly parse a live Claude CLI argv for a single exact `--resume <uuid>` session."""
    from ce_coordinator_launch import UUID as LAUNCH_UUID

    if (not isinstance(argv, list) or not 2 <= len(argv) <= 8
            or any(not isinstance(a, str) or not a or '\0' in a or len(a) > 16384 for a in argv)
            or Path(argv[0]).name != 'claude'):
        return None
    seen = set()
    session = None
    words = iter(argv[1:])
    for word in words:
        name, equals, value = word.partition('=')
        if name in seen:
            return None
        if name == '--dangerously-skip-permissions':
            if equals:
                return None
        elif name in _CLAUDE_RESUME_VALUE_FLAGS:
            value = value if equals else next(words, '')
            if not value or value.startswith('-'):
                return None
            if name == '--resume':
                session = value
        else:
            return None
        seen.add(name)
    return session if session and LAUNCH_UUID.fullmatch(session) else None


def _folder_display_parent(roots, dispatcher, repo_name):
    from ce_roles_thin import placement as role_placement

    try:
        expected = role_placement('lead', repo_name) if dispatcher == 'lead' else role_placement('director')
    except (ValueError, KeyError, TypeError):
        return ''
    root = roots.get(expected['worktree']) if expected is not None else None
    if root is None or any(root.get(k) != expected[k] for k in ('role', 'project')):
        return ''
    return _role_id(root) or ''


def _read_resumed_folder_analyst_candidate(terminal, ident, roots, live_handles, *, remaining_budget=None):
    """Verify old canonical folder receipt, dead old process, persisted Pod scope and trusted statusLine."""
    from ce_coordinator_launch import (
        Refused as LaunchRefused, _canonical_supported_agent, _read_folder_status_entry,
        _recorded_process_state, _valid_clean_terminal_token, _valid_folder_analyst_record,
        _valid_terminal_binding_dict, _verify_persisted_folder_objective_binding,
        analyst_objective_id, analyst_status_path, valid_analyst_route, valid_analyst_topic,
    )
    from ce_roles_thin import RecordError, read_status_file, status_directory, status_path

    if ident.get('provider') != 'claude':
        return None
    if remaining_budget is not None and remaining_budget() < status.MIN_READ_SECONDS:
        return None
    try:
        live_path = analyst_status_path(
            ident['worktree_path'], ident['handle'], workspace_id=ident['worktree_id'],
        )
        ws_fd = status_directory(live_path.parent)
    except (OSError, ValueError, KeyError, TypeError, LaunchRefused, RecordError):
        return None
    try:
        try:
            os.lstat(live_path.name, dir_fd=ws_fd)
            return None  # Current pane's own receipt exists (and failed normal proof): never fall back.
        except FileNotFoundError:
            pass
        analyst_names = []
        with os.scandir(ws_fd) as entries:
            for count, entry in enumerate(entries, 1):
                if count > FOLDER_RESUMED_RECEIPT_SCAN_LIMIT:
                    return None
                if remaining_budget is not None and remaining_budget() < status.MIN_READ_SECONDS:
                    return None
                if entry.name.endswith('.analyst'):
                    analyst_names.append(entry.name)
        if len(analyst_names) != 1:
            return None
        receipt_name = analyst_names[0]
        record, _ = _read_folder_status_entry(ws_fd, receipt_name)
    except (OSError, ValueError, KeyError, TypeError, LaunchRefused, RecordError, RecursionError):
        return None
    finally:
        os.close(ws_fd)

    old_binding = record.get('terminal')
    if (not _valid_terminal_binding_dict(old_binding)
            or not _valid_clean_terminal_token(old_binding['incarnationId'])
            or not _valid_clean_terminal_token(old_binding['tabId'], forbid_colon=True)
            or not _valid_clean_terminal_token(old_binding['leafId'], forbid_colon=True)
            or old_binding['handle'] in live_handles
            or old_binding['incarnationId'] == ident['incarnation_id']
            or old_binding['worktreePath'] != ident['worktree_path']
            or old_binding['worktreeId'] != ident['worktree_id']):
        return None
    try:
        if analyst_status_path(
            old_binding['worktreePath'], old_binding['handle'], workspace_id=old_binding['worktreeId'],
        ).name != receipt_name:
            return None
    except (OSError, ValueError, KeyError, TypeError, LaunchRefused):
        return None
    validated = _valid_folder_analyst_record(record, binding=old_binding)
    if validated is None:
        return None
    repo_name, task_slug = validated
    if (record.get('analysts_project_id') != ident['project_id']
            or record.get('workspace_instance_id') != ident['workspace_instance_id']
            or record.get('workspace_id') != ident['worktree_id']
            or record.get('workspace_selector') != ident['workspace_selector']
            or record.get('parent') != ident['parent']
            or record.get('placement') != ident['placement']
            or not valid_analyst_topic(record.get('topic'))
            or ('objective_delivery' in record and record.get('objective_delivery') != 'none')):
        return None
    from ce_coordinator_launch import analyst_objective_binding
    expected_obj = analyst_objective_id(
        ident['worktree_path'], analyst_objective_binding(record, old_binding), record['run'],
        task=task_slug, workspace_id=ident['worktree_id'],
    )
    dispatcher = record.get('dispatcher_role')
    if record.get('objective') != expected_obj or dispatcher not in ('director', 'lead'):
        return None
    display_parent = _folder_display_parent(roots, dispatcher, repo_name)
    route = record.get('route')
    if (not display_parent or not isinstance(route, dict)
            or _canonical_supported_agent(route.get('agent')) != 'claude'
            or not valid_analyst_route(route)):
        return None
    if 'requested_route' in record:
        req = record.get('requested_route')
        if (not isinstance(req, dict)
                or _canonical_supported_agent(req.get('agent')) is None
                or not valid_analyst_route(req)):
            return None
    projection = record.get('projection')
    nonce = projection.get('status_nonce') if isinstance(projection, dict) else None
    if (not isinstance(projection, dict) or set(projection) != {'status_task', 'status_nonce'}
            or projection.get('status_task') != task_slug
            or not isinstance(nonce, str) or re.fullmatch(r'[0-9a-f]{32}', nonce) is None):
        return None
    expected_session = f'{nonce[:8]}-{nonce[8:12]}-{nonce[12:16]}-{nonce[16:20]}-{nonce[20:]}'
    if (_recorded_process_state(record) != 'gone'
            or (remaining_budget is not None and remaining_budget() < status.MIN_READ_SECONDS)):
        return None
    try:
        _verify_persisted_folder_objective_binding(
            repository='folder-' + ident['project_id'],
            obj_id=expected_obj,
            worktree=ident['worktree_path'],
            run_id=record['run'],
            workspace_selector=ident['workspace_selector'],
            workspace_instance_id=ident['workspace_instance_id'],
            refusal_code='analyst_pod_open_failed',
        )
        sample = read_status_file(status_path(repo_name, nonce, task_slug))
    except (OSError, ValueError, KeyError, TypeError, LaunchRefused, RecordError, RecursionError, st.StoreError):
        return None
    if (not isinstance(sample, dict) or type(sample.get('schema')) is not int
            or sample.get('schema') != 1 or sample.get('session_id') != expected_session):
        return None
    return {
        'terminal': terminal,
        'ident': ident,
        'record': record,
        'repo': repo_name,
        'dispatcher': dispatcher,
        'display_parent': display_parent,
        'session_id': expected_session,
        'old_handle': old_binding['handle'],
        'objective': expected_obj,
    }


def _claimed_claude_sessions(argv, target_sessions):
    claimed = set()
    for arg in argv:
        lower = arg.lower()
        for sid in target_sessions:
            if sid in lower:
                claimed.add(sid)
    return claimed


def _find_resumed_claude_processes(candidates, *, remaining_budget=None, is_halted=None, proc=Path('/proc')):
    """One bounded `/proc` scan proving an exact unique live owner foreground Claude `--resume` per candidate."""
    from ce_admin_fam_pod import LAUNCHER_SCAN_S, LauncherScan
    from ce_coordinator_launch import Refused as LaunchRefused, analyst_pane_matches, process_arguments
    from ce_roles_thin import (
        RecordError, in_orca_service, orca_service_group_before, process_stat, provider_process,
    )

    if not candidates or (is_halted and is_halted()):
        return set()
    rem = remaining_budget() if remaining_budget is not None else None
    if rem is not None and rem < status.MIN_READ_SECONDS:
        return set()
    budget = LauncherScan(seconds=min(LAUNCHER_SCAN_S, float(rem)) if rem is not None else LAUNCHER_SCAN_S,
                          clock=time.monotonic)
    read = budget.call
    try:
        service = read(orca_service_group_before, budget.deadline)
        if not service or (is_halted and is_halted()):
            return set()
        _, control_group = service
        uid = c.uidgid()[0]
        target_cwds = {cand['ident']['worktree_path'] for cand in candidates}
        target_sessions = {cand['session_id'] for cand in candidates}
        session_claimants = {}
        matches = {cand['node']: [] for cand in candidates}
        conflicted = set()
        for path in proc.iterdir():
            if is_halted and is_halted():
                return set()
            budget.entry()
            if not path.name.isdecimal() or int(path.name) <= 1:
                continue
            pid = int(path.name)
            try:
                row = read(process_stat, pid, proc=proc, include_session=True)
                if row['uid'] != uid:
                    continue
                try:
                    pinned = read(provider_process, pid, proc=proc)
                except PermissionError as error:
                    if error.filename != str(path / 'exe'):
                        raise
                    # An unreadable executable cannot vouch for a session. Rule out only
                    # this unchanged process's complete, readable nonclaiming invocation.
                    argv = read(process_arguments, path)
                    if (not argv or not argv[0] or not all(_is_valid_utf8(arg) for arg in argv)
                            or _claimed_claude_sessions(argv, target_sessions)
                            or read(process_stat, pid, proc=proc, include_session=True) != row):
                        return set()
                    continue
                except RecordError as error:
                    if str(error) == 'The native provider executable is not an installed Claude version.':
                        continue
                    raise
                if pinned is None:
                    continue
                if pinned != {'pid': row['pid'], 'start_ticks': row['start_ticks']}:
                    return set()
                argv = read(process_arguments, path)
                for sid in _claimed_claude_sessions(argv, target_sessions):
                    session_claimants.setdefault(sid, set()).add(pid)
                if row['group'] != row['foreground'] or row['group'] <= 0 or not row['tty']:
                    continue
                cwd = read(os.readlink, path / 'cwd')
                if cwd not in target_cwds:
                    continue
                if not read(in_orca_service, pid, control_group, proc=proc):
                    continue
                pane_hits = [
                    cand for cand in candidates
                    if cand['ident']['worktree_path'] == cwd and read(analyst_pane_matches, path, cand['ident']['binding'], unique=True)
                ]
                if len(pane_hits) == 1:
                    matches[pane_hits[0]['node']].append((row, argv))
                elif pane_hits:
                    conflicted.update(cand['node'] for cand in pane_hits)
            except (FileNotFoundError, ProcessLookupError, LaunchRefused, RecordError) as error:
                if isinstance(error, RecordError) and str(error) != 'Process exited':
                    return set()
                try:
                    read(process_stat, pid, proc=proc)
                except (FileNotFoundError, ProcessLookupError):
                    continue
                except RecordError as err2:
                    if str(err2) == 'Process exited':
                        continue
                    return set()
                return set()

        verified = []
        for cand in candidates:
            node = cand['node']
            if node in conflicted or len(matches[node]) != 1:
                continue
            row, argv = matches[node][0]
            resumed_sid = _parse_resumed_claude_session(argv)
            if resumed_sid == cand['session_id']:
                if session_claimants.get(cand['session_id']) != {row['pid']}:
                    continue
            elif (_is_plain_live_claude_argv(argv)
                  and _tab_role({'tab_title': status._dict(cand.get('terminal')).get('title')}) == 'analyst'):
                if session_claimants.get(cand['session_id']):
                    continue
            else:
                continue
            pid = row['pid']
            p = proc / str(pid)
            if (read(process_stat, pid, proc=proc, include_session=True) != row
                    or read(os.readlink, p / 'cwd') != cand['ident']['worktree_path']
                    or not read(analyst_pane_matches, p, cand['ident']['binding'], unique=True)
                    or not read(in_orca_service, pid, control_group, proc=proc)
                    or read(process_arguments, p) != argv
                    or read(provider_process, pid, proc=proc) != {'pid': pid, 'start_ticks': row['start_ticks']}
                    or read(process_stat, pid, proc=proc, include_session=True) != row):
                continue
            verified.append((cand, pid))
        if (not verified or (is_halted and is_halted())
                or read(orca_service_group_before, budget.deadline) != service
                or (is_halted and is_halted())):
            return set()
        keys = lambda cand, pid: (
            cand['ident']['worktree_id'],
            cand['ident']['incarnation_id'],
            cand['session_id'],
            cand['objective'],
            cand['old_handle'],
            pid,
        )
        counts = [{} for _ in range(6)]
        for cand, pid in verified:
            for bucket, val in zip(counts, keys(cand, pid)):
                bucket[val] = bucket.get(val, 0) + 1
        return {cand['node'] for cand, pid in verified if all(b[v] == 1 for b, v in zip(counts, keys(cand, pid)))}
    except Exception:
        return set()


def _folder_agent_seats(read, roles, folder_terminals, runtime, *, observed_at,
                        adoption_reads_used=0, designer_reads_used=0, remaining_budget=None,
                        deadline=None, is_halted=None, on_cleanup_unknown=None, is_sources=False, gaps=None,
                        raw_handle_counts=None, raw_workspace_counts=None, get_roster=None,
                        folder_ps_states=None):
    """Independent folder Analyst and same-folder Designer pass (zero PS data; terminal-derived order)."""
    from ce_coordinator_launch import (
        ANALYST_LABEL, analyst_run_binding, read_folder_analyst_seat, read_folder_designer_seat,
        valid_analyst_topic_title,
    )
    from ce_hermes_broker import ReadCleanupUnknown, Refusal as ObserveRefusal

    if remaining_budget is None and deadline is not None:
        remaining_budget = lambda: deadline - time.monotonic()
    current = getattr(read, 'agent_analyst_run', None)
    if not folder_terminals or current is None or (is_halted and is_halted()):
        return []
    use_bounded_sources = (
        is_sources and 'agent_analyst_run' not in getattr(read, '__dict__', {})
        and type(read).agent_analyst_run is status.Sources.agent_analyst_run
    )
    roots = {}
    for role in roles:
        if not isinstance(role, dict) or not isinstance(path := role.get('worktree'), str):
            continue
        name, state = role.get('role'), role.get('state')
        # The parked Director still has a map row. This is display parentage only.
        if (name == 'director' and state in ('running', 'parked')) or (name == 'lead' and state == 'running'):
            roots[path] = None if path in roots else role

    adoption_reads = adoption_reads_used
    proved_analysts = []
    unresolved_candidates = []
    for node, terminal, ident in folder_terminals:
        if is_halted and is_halted():
            if gaps is not None and FOLDER_BLOCK_GAP not in gaps:
                gaps.append(FOLDER_BLOCK_GAP)
            return []
        if adoption_reads >= 8:
            break
        if remaining_budget is not None and remaining_budget() < status.MIN_READ_SECONDS:
            break
        launch, verified_ident = read_folder_analyst_seat(terminal)
        if launch is None or verified_ident is None:
            unresolved_candidates.append((node, terminal, ident))
            continue
        dispatcher = launch['dispatcher_role']
        repo_name = launch['studied_repo']
        display_parent = _folder_display_parent(roots, dispatcher, repo_name)
        if is_halted and is_halted():
            if gaps is not None and FOLDER_BLOCK_GAP not in gaps:
                gaps.append(FOLDER_BLOCK_GAP)
            return []
        if adoption_reads >= 8:
            break
        rem = remaining_budget() if remaining_budget is not None else None
        if rem is not None and rem < status.MIN_READ_SECONDS:
            break
        adoption_reads += 1
        expected_run = launch['run'], launch['run_generation']
        try:
            if use_bounded_sources:
                if getattr(read, '_native_halted', False):
                    observed_run = None
                else:
                    timeout = min(2.0, float(rem)) if rem is not None else 2.0
                    effective_deadline = (
                        deadline if deadline is not None else time.monotonic() + timeout
                    )
                    try:
                        reply = read.native.orca(
                            'orchestration', 'run-current', '--from', terminal['handle'],
                            timeout=timeout, bounded_read=True,
                            deadline=effective_deadline, min_timeout=status.MIN_READ_SECONDS,
                        )
                    except ReadCleanupUnknown as error:
                        if hasattr(read, '_mark_cleanup_unknown'):
                            read._mark_cleanup_unknown(error)
                        raise
                    if (isinstance(reply, dict) and reply.get('ok') is True
                            and status._dict(reply.get('_meta')).get('runtimeId') == runtime):
                        observed_run = analyst_run_binding(
                            status._dict(status._dict(reply.get('result')).get('run')),
                            terminal['handle'], launch['topic'],
                        )
                    else:
                        observed_run = None
            else:
                observed_run = current(runtime, terminal['handle'], topic=launch['topic'])
            if observed_run != expected_run:
                continue
        except ReadCleanupUnknown as error:
            if on_cleanup_unknown is not None:
                on_cleanup_unknown(error)
            if gaps is not None and FOLDER_BLOCK_GAP not in gaps:
                gaps.append(FOLDER_BLOCK_GAP)
            return []
        except (OSError, RuntimeError, ValueError, TimeoutError, ObserveRefusal):
            continue
        if is_halted and is_halted():
            if on_cleanup_unknown is not None:
                on_cleanup_unknown(None)
            if gaps is not None and FOLDER_BLOCK_GAP not in gaps:
                gaps.append(FOLDER_BLOCK_GAP)
            return []
        route = launch['route']
        requested = launch.get('requested_route', route)
        resumed = 'resume_session' in launch
        unconfirmed = resumed and route.get('model') is None
        shown = requested if unconfirmed else route
        typed_shown = _typed_route(shown)
        topic = _folder_text(launch['topic'], 160)
        a_ps_state = _validated_folder_ps_state(folder_ps_states, verified_ident, terminal)
        row = _folder_seat_base(node, terminal, verified_ident,
                                observed_at=observed_at, ps_state=a_ps_state)
        row.update(
            project=_folder_text(repo_name, 100),
            where=topic,
            assigned_role='analyst',
            analyst_parent=_valid_utf8_text(display_parent),
            topic=topic,
            agent_title=_folder_text(ANALYST_LABEL + topic, 200),
            dispatcher_role=_folder_text(dispatcher, 40),
            analyst_requested_route=requested,
            run=_valid_utf8_text(expected_run[0]),
            **_analyst_progress(verified_ident['worktree_path'], launch.get('evidence_dir'), project=repo_name),
        )
        if valid_analyst_topic_title(topic_title := launch.get('topic_title')):
            row['topic_title'] = topic_title
        if typed_shown and _same_supported_agent(typed_shown['agent'], verified_ident['provider']):
            row.update(model=_folder_text(typed_shown['model'], 100),
                       effort=_folder_text(typed_shown['effort'], 32),
                       model_source='OS resumed route unconfirmed' if unconfirmed else 'OS launch record')
            if not unconfirmed:
                row['effective_route'] = typed_shown
        else:
            row.update(model='', effort='', model_source='no launch record')
        if resumed:
            row['analyst_resumed'] = True
        row = _sanitize_folder_value(row)
        proved_analysts.append((node, terminal, row, {
            'ident': verified_ident,
            'repo': repo_name,
            'task': launch['task_slug'],
            'run': expected_run[0],
            'run_generation': expected_run[1],
        }))

    folder_by_wid = {}
    for d_node, d_term, d_ident in folder_terminals:
        folder_by_wid.setdefault(d_ident['worktree_id'], []).append((d_node, d_term, d_ident))

    analyst_nodes = {node for node, _, _, _ in proved_analysts}
    claimed = {}
    claimed_owner = {}
    incomplete = set()
    cache = {}
    reads = designer_reads_used
    budget_out = False
    for a_node, a_term, a_row, meta in proved_analysts:
        if budget_out or (is_halted and is_halted()):
            break
        awid = meta['ident']['worktree_id']
        for d_node, d_term, _d_ident in folder_by_wid.get(awid, ()):
            if d_node == a_node or d_node in analyst_nodes:
                continue
            cache_key = ('folder', d_node, a_node)
            if cache_key in cache:
                rec, verified_d_ident = cache[cache_key]
            else:
                if remaining_budget is not None and remaining_budget() < status.MIN_READ_SECONDS:
                    incomplete.add(d_node)
                    budget_out = True
                    break
                if reads >= DESIGNER_READ_LIMIT:
                    incomplete.add(d_node)
                    continue
                reads += 1
                rec, verified_d_ident = read_folder_designer_seat(
                    d_term, a_term,
                    expected_repo=meta['repo'],
                    expected_task=meta['task'],
                    expected_run=meta['run'],
                    expected_run_generation=meta['run_generation'],
                )
                cache[cache_key] = (rec, verified_d_ident)
            if rec is None or verified_d_ident is None:
                continue
            if d_node in claimed:
                claimed[d_node] = None
                continue
            topic = _folder_text(a_row.get('topic'), 160)
            d_ps_state = _validated_folder_ps_state(folder_ps_states, verified_d_ident, d_term)
            d_row = _folder_seat_base(d_node, d_term, verified_d_ident,
                                      observed_at=observed_at, ps_state=d_ps_state)
            d_row.update(
                project=_folder_text(meta['repo'], 100),
                where=topic or _folder_text(_where(verified_d_ident['worktree_path']), 160),
                assigned_role='designer',
                analyst_parent=_valid_utf8_text(a_node),
                parent_run=meta['run'],
                topic=topic,
                agent_title=_folder_text(('Designer · ' + topic) if topic else 'Designer', 200),
            )
            if 'topic_title' in a_row:
                d_row['topic_title'] = a_row['topic_title']
            stored_route = _designer_stored_route(rec, d_term)
            if stored_route:
                d_row.update(model=_folder_text(stored_route['model'], 100),
                             effort=_folder_text(stored_route['effort'], 32),
                             model_source='OS launch record', effective_route=stored_route)
            else:
                d_row.update(model='', effort='', model_source='no launch record')
            if get_roster is not None:
                if roster_state := _designer_roster_state(get_roster(), runtime, d_term, a_term, meta['run']):
                    d_row['state'] = roster_state
                    d_row.pop('state_since', None)
                    d_row.pop('_state_since_state', None)
            claimed[d_node] = _sanitize_folder_value(d_row)
            claimed_owner[d_node] = a_node

    emitted = []
    for a_node, _a_term, a_row, _meta in proved_analysts:
        emitted.append(a_row)
        for d_node, _d_term, _d_ident in folder_terminals:
            if (claimed_owner.get(d_node) == a_node
                    and claimed.get(d_node) is not None
                    and d_node not in incomplete):
                emitted.append(claimed[d_node])

    proved_wids = {meta['ident']['worktree_id'] for _, _, _, meta in proved_analysts}
    has_raw_counts = isinstance(raw_handle_counts, dict) and isinstance(raw_workspace_counts, dict)
    unique_unresolved = [
        (node, terminal, ident)
        for node, terminal, ident in unresolved_candidates
        if (ident.get('provider') == 'claude'
            and ident['worktree_id'] not in proved_wids
            and len(folder_by_wid[ident['worktree_id']]) == 1
            and raw_workspace_counts.get(ident['worktree_id']) == 1
            and raw_handle_counts.get(ident['handle']) == 1)
    ] if has_raw_counts else []
    if (unique_unresolved and not (is_halted and is_halted())
            and (remaining_budget is None or remaining_budget() >= status.MIN_READ_SECONDS)):
        live_handles = {h for h, count in raw_handle_counts.items() if count > 0}
        eligible = []
        for node, terminal, ident in unique_unresolved[:FOLDER_RESUMED_SEAT_LIMIT]:
            if (is_halted and is_halted()) or (remaining_budget is not None and remaining_budget() < status.MIN_READ_SECONDS):
                break
            cand = _read_resumed_folder_analyst_candidate(
                terminal, ident, roots, live_handles, remaining_budget=remaining_budget,
            )
            if cand is not None:
                cand['node'] = node
                eligible.append(cand)
        verified_nodes = (
            _find_resumed_claude_processes(eligible, remaining_budget=remaining_budget, is_halted=is_halted)
            if eligible and not (is_halted and is_halted()) else set()
        )
        for cand in eligible:
            if cand['node'] not in verified_nodes:
                continue
            record = cand['record']
            topic = _folder_text(record['topic'], 160)
            ps_state = _validated_folder_ps_state(folder_ps_states, cand['ident'], cand['terminal'])
            row = _folder_seat_base(cand['node'], cand['terminal'], cand['ident'],
                                    observed_at=observed_at, ps_state=ps_state)
            resumed_model, resumed_effort = '', ''
            req_route = _typed_route(record.get('requested_route'))
            if req_route and _same_supported_agent(req_route['agent'], cand['ident']['provider']):
                resumed_model = _folder_text(req_route['model'], 100)
                resumed_effort = _folder_text(req_route['effort'], 32)
            else:
                t_model, t_effort = _parse_title_route(cand['terminal'].get('title'))
                if t_model:
                    resumed_model = _folder_text(t_model, 100)
                    resumed_effort = _folder_text(t_effort, 32)
            row.update(
                project=_folder_text(cand['repo'], 100),
                where=topic,
                assigned_role='analyst',
                analyst_parent=_valid_utf8_text(cand['display_parent']),
                topic=topic,
                agent_title=_folder_text(ANALYST_LABEL + topic, 200),
                dispatcher_role=_folder_text(cand['dispatcher'], 40),
                model=resumed_model,
                effort=resumed_effort,
                model_source=FOLDER_RESUMED_SOURCE,
                analyst_resumed=True,
                **_analyst_progress(cand['ident']['worktree_path'], record.get('evidence_dir'), project=cand['repo']),
            )
            if valid_analyst_topic_title(topic_title := record.get('topic_title')):
                row['topic_title'] = topic_title
            emitted.append(_sanitize_folder_value(row))
    return emitted


_TAB_ROUTE_SEGMENT = re.compile(
    r'^[a-z0-9][a-z0-9._-]*/(?:low|med|medium|high|xhigh|max|minimal|ultra)$',
    re.IGNORECASE,
)


def _analyst_unbound_worktree_seats(by_node, facts, analyst_worktrees):
    """Keep unproved live panes in an Analyst worktree explicitly visible and unparented."""
    if not analyst_worktrees:
        return
    for node, terminal in by_node.items():
        if terminal is None or facts.get(node, {}).get('assigned_role'):
            continue
        worktree = terminal.get('worktreePath')
        if worktree not in analyst_worktrees:
            continue
        facts.setdefault(node, {}).update(
            assigned_role='worker',
            unparented=True,
            model='',
            effort='',
            model_source='no launch record',
        )


def _analyst_designer_facts(data, by_node, facts, adopted, *, designer_state=None,
                            runtime=None, worker_handles=None, get_roster=None):
    """Seat verified legacy Git Designers under their live Analysts using validated `ce-designer-launch/v1` records."""
    if designer_state is None:
        designer_state = {'canonical': set(), 'cache': {}, 'reads': [0]}
    analysts = [(node, by_node[node], values) for node, values in sorted(facts.items())
                if values.get('assigned_role') == 'analyst' and by_node.get(node) is not None]
    if not analysts:
        return
    canonical = designer_state['canonical']
    claimed = {}
    incomplete = set()
    child_worktree_ids, by_worktree_id = _designer_worktree_index(data, by_node)
    for a_node, a_term, a_values in analysts:
        awid = a_term.get('worktreeId')
        if not isinstance(awid, str) or not awid:
            continue
        for d_node, d_term in _designer_candidates_for_worktree(awid, child_worktree_ids, by_worktree_id):
            if facts.get(d_node, {}).get('assigned_role'):
                continue
            rec, limited = _read_validated_designer(data, d_node, d_term, a_node, a_term, designer_state)
            if limited:
                incomplete.add(d_node)
                continue
            if rec is None:
                continue
            source = rec.get('source')
            if source == 'launched' or 'parent_run' in rec:
                if (a_node not in adopted
                        or adopted[a_node] != (rec.get('parent_run'), rec.get('parent_run_generation'))):
                    continue
            if source != 'launched' and rec.get('analyst_attestation') == 'canonical_record' and a_node not in canonical:
                continue
            if d_node in claimed:
                claimed[d_node] = None
                continue
            topic = _text(a_values.get('topic'))
            row = dict(
                assigned_role='designer',
                analyst_parent=a_node,
                topic=topic,
                agent_title=('Designer · ' + topic) if topic else 'Designer',
            )
            if project := _text(a_values.get('project')):
                row['project'] = project
            stored_route = _designer_stored_route(rec, d_term)
            if stored_route:
                row.update(model=stored_route['model'], effort=stored_route['effort'],
                           model_source='OS launch record', effective_route=stored_route)
            else:
                row.update(model='', effort='', model_source='no launch record')
            roster_override = False
            if (a_node in adopted and runtime and worker_handles and get_roster is not None
                    and worker_handles.get(d_term.get('handle')) == (d_node, d_term)):
                if roster_state := _designer_roster_state(get_roster(), runtime, d_term, a_term, adopted[a_node][0]):
                    row['state'] = roster_state
                    roster_override = True
            claimed[d_node] = (row, roster_override)
    for d_node, entry in claimed.items():
        if entry is not None and d_node not in incomplete:
            row, roster_override = entry
            target = facts.setdefault(d_node, {})
            target.update(row)
            if roster_override:
                target.pop('state_since', None)
                target.pop('_state_since_state', None)


def _analyst_worker_facts(read, by_node, handles, facts, runtime, now, adopted, *,
                          route_for, reserved=(), deadline=None):
    from ce_coordinator_launch import _is_analysts_root_path

    analysts = [
        (node, term, values['topic'], adopted.get(node))
        for node, values in facts.items()
        if values.get('assigned_role') == 'analyst'
        and (term := by_node.get(node)) is not None
        and not _is_analysts_root_path(term.get('worktreePath'))
        and bool(_terminal_branch(term))
    ]
    if not analysts:
        return
    use_bounded_workers = (
        deadline is not None and isinstance(read, status.Sources)
        and 'agent_analyst_workers' not in getattr(read, '__dict__', {})
        and type(read).agent_analyst_workers is status.Sources.agent_analyst_workers
    )
    children = {}
    parents = {node: terminal for node, terminal, _topic, _binding in analysts}
    worker_rows = (read.agent_analyst_workers(runtime, analysts, deadline=deadline)
                   if use_bounded_workers else read.agent_analyst_workers(runtime, analysts))
    for parent, terminal, run, task, dispatch, raw_title, reply in worker_rows:
        if parents.get(parent) is not terminal:
            continue
        worker = _exact_worker_facts(reply, runtime, run, terminal['worktreePath'], _terminal_branch(terminal),
                                     task, dispatch, handles)
        if not worker:
            continue
        node, effective, source, requested = worker
        if by_node.get(node) is None or node in reserved or facts.get(node, {}).get('assigned_role'):
            continue
        if node in children:
            children[node] = None
            continue
        title = line(raw_title, 140) if isinstance(raw_title, str) else ''
        prefix = re.match(r'^(Challenger|Helper)(?: · |: )', title)
        label = prefix[1] if prefix else 'Helper'
        topic = title[prefix.end():] if prefix else title
        if not topic:
            continue
        result = status._dict(reply.get('result'))
        endpoint = status._dict(result.get('terminal'))
        if any(endpoint.get(key) != by_node[node].get(key) for key in ('ptyId', 'worktreeId')):
            continue
        stage = status._dict(status._dict(result.get('projection')).get('stage'))
        dispatch_row = status._dict(result.get('dispatch'))
        started, stopped = (_orca_dispatch_at(dispatch_row.get(key)) for key in ('dispatchedAt', 'completedAt'))
        if dispatch_row.get('status') == 'dispatched' and dispatch_row.get('completedAt') is None:
            end, activity = now, stage.get('activity')
            if activity not in ('working', 'finishing', 'waiting', 'idle'):
                activity = 'unknown'
        elif (dispatch_row.get('status') in ('completed', 'failed')
              and started is not None and stopped is not None and started <= stopped <= now):
            end, activity = stopped, 'finished'
        else:
            continue
        row = dict(assigned_role=label.lower(), analyst_parent=parent, topic=topic,
                   agent_title=label + ' · ' + topic, analyst_worker_status=activity)
        if started is not None and started <= now:
            row['running_seconds'] = int(end - started)
        row.update(reviewer_route(by_node[node].get('agentIdentity'), label.lower(), title))
        route = route_for(node, (run, task, dispatch), result, terminal)
        if route:
            row.update(model=route['model'], effort=route['effort'], model_source=source,
                       effective_route=route, route_dispatch_id=dispatch)
        else:
            row.update(model='', effort='', model_source='no launch observed' if effective else source)
        if requested is not None:
            row['requested_route'] = requested
            row.setdefault('effective_route', None)
        children[node] = row
    for node, row in children.items():
        if row is not None:
            facts.setdefault(node, {}).update(row)


def _orca_dispatch_at(stamp):
    if not isinstance(stamp, str):
        return None
    if re.fullmatch(r'\d{4}-\d\d-\d\d \d\d:\d\d:\d\d', stamp):
        stamp += '+00:00'  # Orca's native dispatch database stores UTC.
    if not re.fullmatch(r'\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)', stamp):
        return None
    seconds = _seconds(stamp)
    return seconds if seconds is not None and seconds > 0 else None


def _analyst_progress(worktree, evidence_dir=None, *, project=None):
    """Read only the machine-readable first line of the Analyst's existing plan."""
    from ce_coordinator_launch import analyst_evidence_path, direct_worktree
    from ce_roles_thin import status_directory

    try:
        if evidence_dir is None:
            project, task = direct_worktree(worktree)
            folder = c.HOME / 'evidence' / project / task
        else:
            folder = analyst_evidence_path(worktree, evidence_dir, project=project)
        directory = status_directory(folder, private=False)
        try:
            fd = os.open('PLAN.md', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
            with os.fdopen(fd, 'rb', buffering=0) as plan:
                info = os.fstat(plan.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != c.uidgid()[0]
                        or info.st_nlink != 1 or info.st_mode & 0o022):
                    return {}
                first = plan.readline(128)
        finally:
            os.close(directory)
        match = re.fullmatch(rb'Workboard: ([1-9][0-9]{0,5}) / (working|waiting-on-j3w1|advising)\r?\n', first)
        if match:
            return {'analyst_round': int(match[1]), 'analyst_state': match[2].decode('ascii')}
    except (OSError, ValueError):
        pass
    return {}


def _worker_agent_facts(reply, runtime, objective, task, dispatch, handles):
    return _exact_worker_facts(reply, runtime, objective.run, objective.worktree, objective.branch, task, dispatch, handles)


def _exact_worker_facts(reply, runtime, run, worktree, branch, task, dispatch, handles):
    if reply.get('ok') is not True or status._dict(reply.get('_meta')).get('runtimeId') != runtime:
        return None
    result = status._dict(reply.get('result'))
    assigned = status._dict(result.get('dispatch'))
    shown = status._dict(result.get('terminal'))
    observation = status._dict(result.get('observation'))
    worker = status._dict(result.get('worker'))
    projection = status._dict(result.get('projection'))
    liveness = status._dict(projection.get('liveness'))
    node, current = handles.get(shown.get('handle'), (None, {}))
    current_inc = status._pane_incarnation(current) if node else ''
    shown_inc = status._pane_incarnation(shown) if node else ''
    if (not node or not branch
            or observation.get('exactWorker') is not True
            or observation.get('status') != 'live'
            or ('verdict' in liveness and liveness.get('verdict') != 'live')
            or assigned.get('id') != dispatch or assigned.get('taskId') != task or assigned.get('runId') != run
            or assigned.get('assigneeHandle') != current.get('handle')
            or not current_inc or shown_inc != current_inc
            or assigned.get('processIncarnation') != current_inc
            or assigned.get('assigneePaneKey') != current['tabId'] + ':' + current['leafId']
            or worker.get('dispatchId') not in (None, dispatch)
            or worker.get('agentTerminalHandle') not in (None, current.get('handle'))
            or worker.get('runtimeEpoch') not in (None, runtime)
            or (worker.get('worktreeId') is not None and current.get('worktreeId')
                and worker.get('worktreeId') != current.get('worktreeId'))
            or not _same_agent_terminal(shown, current)
            or current['worktreePath'] == worktree and _terminal_branch(current) != branch):
        return None
    options = status._dict(worker.get('startOptions'))
    launch = status._dict(options.get('launch'))
    effective = _worker_launch_claim(result)
    requested = _typed_route(launch.get('requested'))
    if effective and _same_supported_agent(effective['agent'], current.get('agentIdentity')):
        return node, effective, 'Orca launch route', requested
    return node, None, 'no launch observed' if effective is not None or requested is not None else 'no launch record', requested


def _releases(data, edge):
    """The local release and the independent gateway's latest version observation."""
    dev = status._dict(data.get('dev'))
    version = status._version(dev.get('version')) if dev.get('state') == 'ok' else None
    rows = [{'id': 'dev', 'product': 'OS', 'version': version or '', 'at': '', 'record': '',
             'read': 'installed release record' if version else 'unknown'}]
    reading = status.gateway_reading(_list(data.get('operations')), edge)
    gateway = {'id': 'edge', 'product': 'ce-edge', 'version': '', 'read': 'unknown', 'at': '', 'record': ''}
    if reading:
        at, observed, ident = reading
        gateway['at'] = at.isoformat()
        if observed:
            gateway.update(version=observed, read='observed by edge.health', record=ident)
    return rows + [gateway]


def _release_date(value):
    if isinstance(value, str) and len(value) == 10:
        try:
            if dt.date.fromisoformat(value).isoformat() == value:
                return value
        except ValueError:
            pass
    return None


def _release_evidence(value, host):
    fact = status._dict(value)
    state, source = _text(fact.get('state')), fact.get('source')
    version = status._version(fact.get('version'))
    if source not in RELEASE_SOURCES[host].get(state, ()) or not version:
        return status._release_fact()
    commit = status._hex(fact.get('commit'), 40)
    manifest = status._hex(fact.get('manifest_digest'), 64)
    if state == 'verified' and (not commit or not (manifest or source == 'dev.release.install')):
        return status._release_fact()
    record = _text(fact.get('record'))
    record = status._hex(record, 32) if source == 'release-update-status.json' else (
        record if st.OP_ID.fullmatch(record) else None)
    # A VERSION reading carries no commit, tree or manifest.
    identity = dict(commit=commit, tree=status._hex(fact.get('tree'), 40), manifest_digest=manifest)
    return dict(status._release_fact(state, version=version, source=source, record=record,
                                    **(identity if state == 'verified' else {})),
                date=_release_date(fact.get('date')))


def _stale_release_history(release):
    """Clear current host facts from a shaped release display, retaining dated install receipts."""
    current = status._dict(release.get('current'))
    history = status._dict(release.get('history'))
    for host in RELEASE_HOSTS:
        latest = current.get(host)
        if not isinstance(latest, dict):
            continue
        receipts = history.get(host)
        if (isinstance(receipts, list) and latest.get('state') == 'verified'
                and latest.get('date') and latest.get('record')):
            receipts.insert(0, latest)
        current[host] = status._release_fact()
    gaps = release.get('gaps')
    gap = 'Release readings: stale snapshot; current versions unknown'
    if isinstance(gaps, list) and RELEASE_HISTORY_UNAVAILABLE not in gaps and gap not in gaps:
        gaps.append(gap)


def _release_history_growth(build, *, compact=False):
    history = build.get('release_history')
    if not isinstance(history, dict):
        return 0
    # The notes stay fixed and catalog markers only shrink. A current receipt can move into history.
    aged = deepcopy({key: history[key] for key in ('current', 'history', 'gaps') if key in history})
    separators = (',', ':') if compact else None
    before = len(json.dumps(aged, separators=separators))
    _stale_release_history(aged)
    return max(0, len(json.dumps(aged, separators=separators)) - before)


def _store_issue_title(titles, ident, title):
    repo, number = ident.rsplit('#', 1)
    if repo.casefold() == 'os':
        titles['#' + number] = title
    titles[ident] = title
    titles[ident.casefold()] = title
    full = f'{c.OWNER}/{ident}'
    titles[full] = title
    titles[full.casefold()] = title


def _release_issue_titles(work_rows, *, github_items=None):
    titles = {}
    for item in _list(github_items):
        if not isinstance(item, dict):
            continue
        repository = status._dict(item.get('repository')).get('nameWithOwner')
        number = item.get('number')
        if not isinstance(repository, str) or type(number) is not int or number <= 0:
            continue
        ident = _repo(repository) + '#' + str(number)
        if not ROW_ID.fullmatch(ident):
            continue
        title = line(_text(item.get('title')), 140)
        if title:
            _store_issue_title(titles, ident, title)
    for row in _list(work_rows):
        if not isinstance(row, dict):
            continue
        ident = row.get('id')
        if not isinstance(ident, str) or not ROW_ID.fullmatch(ident):
            continue
        title = line(_text(row.get('title') or row.get('item')), 140)
        if not title:
            continue
        _store_issue_title(titles, ident, title)
    return titles


def _retained_release_issue_names(previous):
    """Extract exact-version, exact-issue-ref retained titles from a prior generated board snapshot."""
    prev = status._dict(previous)
    retained = {}

    def absorb(rows, *, ce_only=False):
        for row in _list(rows):
            if not isinstance(row, dict):
                continue
            if ce_only and row.get('product') != 'OS':
                continue
            version = status._version(row.get('version'))
            raw_names = row.get('issue_names')
            if not version or not isinstance(raw_names, dict) or not raw_names:
                continue
            row_issues = {
                ref for ref in _list(row.get('issues'))[:RELEASE_ISSUES]
                if isinstance(ref, str) and len(ref) <= 100 and status.RELEASE_ISSUE.fullmatch(ref)
            }
            if not row_issues:
                continue
            by_ref = retained.setdefault(version, {})
            for ref, val in raw_names.items():
                if not isinstance(ref, str) or ref not in row_issues or not isinstance(val, str):
                    continue
                title = line(_text(val), 140)
                if title:
                    by_ref.setdefault(ref, title)

    absorb(status._dict(prev.get('release_history')).get('notes'), ce_only=False)
    absorb(prev.get('release_rows'), ce_only=True)
    return retained


def _row_issue_names(issues, issue_titles, existing=None, *, stale=False):
    names = {}
    existing_map = existing if isinstance(existing, dict) else {}
    titles_map = issue_titles if isinstance(issue_titles, dict) else {}
    for ref in _list(issues)[:RELEASE_ISSUES]:
        if not isinstance(ref, str) or len(ref) > 100 or not status.RELEASE_ISSUE.fullmatch(ref):
            continue
        title = ''
        if not stale:
            title = line(_text(titles_map.get(ref) or titles_map.get(ref.casefold())), 140)
        if not title and isinstance(existing_map.get(ref), str):
            title = line(_text(existing_map.get(ref)), 140)
        if not title and stale:
            title = line(_text(titles_map.get(ref) or titles_map.get(ref.casefold())), 140)
        if title:
            names[ref] = title
    return names


def _populate_release_catalog_issue_names(board, previous=None):
    """Populate durable issue_names on OS catalog rows before publishing om-status.json."""
    if not isinstance(board, dict) or not isinstance(board.get('release_rows'), list):
        return
    work_titles = _release_issue_titles(board.get('work'))
    retained_by_version = _retained_release_issue_names(previous)
    note_names_by_version = {}
    for note in _list(status._dict(board.get('release_history')).get('notes')):
        if not isinstance(note, dict):
            continue
        version = status._version(note.get('version'))
        raw_names = note.get('issue_names')
        if version and isinstance(raw_names, dict) and raw_names:
            note_names_by_version[version] = raw_names
    enriched = []
    for row in board['release_rows']:
        if not isinstance(row, dict):
            enriched.append(row)
            continue
        entry = dict(row)
        if entry.get('product') == 'OS':
            version = status._version(entry.get('version'))
            existing = {}
            if isinstance(entry.get('issue_names'), dict):
                existing.update(entry['issue_names'])
            if version and version in retained_by_version:
                for ref, val in retained_by_version[version].items():
                    existing.setdefault(ref, val)
            if version and version in note_names_by_version:
                # Freshly resolved note names (work + closed + retained) win over stale cached row names.
                existing.update(note_names_by_version[version])
            names = _row_issue_names(entry.get('issues'), work_titles, existing, stale=False)
            if names:
                entry['issue_names'] = names
            else:
                entry.pop('issue_names', None)
        enriched.append(entry)
    board['release_rows'] = enriched


def _release_catalog_rows(value, *, stale, issue_titles=None):
    out = []
    for row in _list(value):
        if not isinstance(row, dict):
            continue
        entry = dict(row, **{host: None for host in RELEASE_HOSTS if stale and row.get(host) == 'now'})
        entry.pop('edge', None)
        if stale and 'prerelease' in entry:
            # A retained snapshot cannot say which version is Latest or what main contains now.
            for key in ('publication', 'prerelease', 'title', 'summary'):
                entry.pop(key, None)
        if entry.get('publication') != 'published' and not (
                entry.get('publication') == 'prepared' and entry.get('product') == 'OS' and not stale
                and entry.get('prerelease') is True):
            entry.pop('publication', None)
        if isinstance(entry.get('title'), str):
            clean_title = line(_text(entry['title']), 140)
            if clean_title:
                entry['title'] = clean_title
            else:
                entry.pop('title', None)
        else:
            entry.pop('title', None)
        names = _row_issue_names(entry.get('issues'), issue_titles, entry.get('issue_names'), stale=stale)
        if names:
            entry['issue_names'] = names
        else:
            entry.pop('issue_names', None)
        out.append(entry)
    return out


_VERSION_PART_SPLIT = re.compile(r'[.+-]')
_VERSION_LEADING_INT = re.compile(r'^\s*(\d+)')


def _dashboard_version_key(version):
    """Dashboard-equivalent version sort key (matches ce-work-read.js versionCmp)."""
    parts = []
    for part in _VERSION_PART_SPLIT.split(str(version)):
        match = _VERSION_LEADING_INT.match(part)
        parts.append(int(match.group(1)) if match else 0)
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def _dashboard_detail_indices(rows, *, ce_only=False, limit=5):
    """Return indices of the top `limit` eligible OS rows using Dashboard's version ordering."""
    eligible = []
    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        if ce_only and row.get('product') != 'OS':
            continue
        version = line(_text(row.get('version')), 40)
        if not version or not _release_date(row.get('date')):
            continue
        eligible.append((idx, _dashboard_version_key(version)))
    eligible.sort(key=lambda item: item[1], reverse=True)
    return {idx for idx, _ in eligible[:limit]}


def _release_install_series(found, today, *, stale):
    """Count recorded dev installations, preserving gaps and lower bounds."""
    dev_days = status._dict(found.get('dev_install_days'))
    end = dt.date.fromisoformat(today)
    series = []
    for offset in range(13, -1, -1):
        day = (end - dt.timedelta(days=offset)).isoformat()
        dev_day = status._dict(dev_days.get(day))
        count = dev_day.get('count')
        lower_bound = stale or dev_day.get('lower_bound') is True
        dev = count if type(count) is int and 0 <= count <= 10_000 and (count or not lower_bound) else None
        series.append(dict(date=day, dev=dev, dev_lower_bound=dev is not None and lower_bound))
    return series


def _release_history(value, *, stale=False, issue_titles=None, retained_issue_names=None):
    """Compact board data. Host facts preserve their identities and changelog notes carry version labels."""
    data = status._dict(value)
    gaps = [line(g, 200) for g in _list(data.get('gaps'))[:24] if isinstance(g, str)]
    notes, current, history = [], {}, {}
    if not data:
        gaps.append(RELEASE_HISTORY_UNAVAILABLE)
    raw_notes = _list(data.get('notes'))
    clipped_issues = False
    retained_map = retained_issue_names if isinstance(retained_issue_names, dict) else {}
    for row in raw_notes[:status.RELEASE_NOTE_LIMIT]:
        note = status._dict(row)
        version, date = status._version(note.get('version')), _release_date(note.get('date'))
        if version and date:
            refs = _list(note.get('issues'))
            issues = [ref for ref in refs[:RELEASE_ISSUES] if isinstance(ref, str) and len(ref) <= 100
                      and status.RELEASE_ISSUE.fullmatch(ref)]
            clipped_issues |= len(issues) != len(refs)
            publication = note.get('publication')
            entry = dict(version=version, date=date, summary=line(_text(note.get('summary')), 300),
                         issues=issues, publication=publication if publication == 'published'
                         else 'unknown')
            if isinstance(note.get('title'), str):
                title = line(_text(note['title']), 140)
                if title:
                    entry['title'] = title
            existing_names = {}
            prior_names = retained_map.get(version)
            if isinstance(prior_names, dict):
                existing_names.update(prior_names)
            if isinstance(note.get('issue_names'), dict):
                existing_names.update(note['issue_names'])
            names = _row_issue_names(issues, issue_titles, existing_names, stale=stale)
            if names:
                entry['issue_names'] = names
            notes.append(entry)
    if (data and not isinstance(data.get('notes'), list)) or len(notes) != len(raw_notes):
        gaps.append('Release notes: some dated entries unavailable')
    if clipped_issues:
        gaps.append('Release notes: some issue references omitted')

    for host in RELEASE_HOSTS:
        observed = status._dict(data.get('current')).get(host)
        latest = _release_evidence(observed, host)
        if data and latest['state'] == 'unknown' and status._dict(observed).get('state') != 'unknown':
            gaps.append(host.title() + ' current release: reading unavailable')
        rows = status._dict(data.get('history')).get(host)
        receipts = [_release_evidence(row, host) for row in _list(rows)[:status.RELEASE_RECEIPT_LIMIT]]
        history[host] = [r for r in receipts if r['state'] == 'verified' and r['date'] and r['record']]
        if data and (not isinstance(rows, list) or len(history[host]) != len(rows)):
            gaps.append(host.title() + ' install history: some receipts unavailable')
        current[host] = latest
    release = dict(association='version-only',
                   notes=notes, current=current, history=history, gaps=list(dict.fromkeys(gaps)))
    if stale:
        _stale_release_history(release)
    return release


def _agents(data, pods, *, gaps=None, folder_aliases=None, role_neighbours=None):
    """Who runs where: the role records (with their route), then Orca's other live agents.
    `path` is the worktree; a role row's `tab` is its own tab's Orca state (_tab), for the claude.ai page."""
    out, owned = [], set()
    orca = data.get('orca') if isinstance(data.get('orca'), dict) else None
    for role in _list(data.get('roles')):
        if not isinstance(role, dict) or role.get('state') in (None, 'reserved', 'retired'):
            continue
        effective = _typed_route(role.get('effective_route'))
        requested = _typed_route(role.get('requested_route'))
        route = effective or requested
        raw_route = next((r for r in (role.get('effective_route'), role.get('requested_route')) if isinstance(r, dict)), {})
        agent_name = route['agent'] if route else line(raw_route.get('agent'), 40)
        worktree = role.get('worktree')
        worktree_str = worktree if isinstance(worktree, str) else ''
        entry = {'id': _role_id(role),
                 'who': _role_label(role), 'project': line(role.get('project') or '', 100),
                 'where': _where(worktree_str), 'agent': agent_name,
                 'model': route['model'] if route else '', 'effort': route['effort'] if route else '',
                 'state': line(role.get('state'), 40), 'source': 'role record', 'path': _where(worktree_str),
                 'tab': _tab(orca, worktree_str, agent_name or None)}
        if not route:
            entry['model_source'] = 'no launch record'
        out.append(entry)
        if worktree_str:
            owned.add(worktree_str)
    from ce_coordinator_launch import _is_analysts_root_path

    try:
        complete, runtime, _, _ = _complete_local_orca(data)
        folder_states = _folder_ps_states(data, runtime) if complete else {}
        trees = _list((orca or {}).get('worktrees'))
        for tree_index, tree in enumerate(trees):
            if not isinstance(tree, dict):
                continue
            raw_path = tree.get('path')
            if not isinstance(raw_path, str) or not raw_path:
                continue
            standing = raw_path in owned
            if standing and role_neighbours is None:
                continue
            is_folder = _is_analysts_root_path(raw_path)
            wid = tree.get('worktreeId')
            path_utf8 = _is_valid_utf8(raw_path)
            display_path = _utf8_where(raw_path)
            for index, agent in enumerate(_list(tree.get('agents'))):
                if not isinstance(agent, dict):
                    continue
                if standing and (tree.get('hostId') != 'local' or agent.get('hasLivePty') is not True):
                    continue
                pane_key = agent.get('paneKey')
                raw_agent = agent.get('agentType')
                ps_agent = (line(raw_agent, 40) or 'unknown') if _is_valid_utf8(raw_agent) else 'unknown'
                if is_folder:
                    row_id = _orca_folder_ps_id(wid, pane_key, tree_index, index)
                    local_pane = tree.get('hostId') == 'local' and row_id.startswith('orca-folder-ps:')
                    if folder_aliases is not None and local_pane:
                        folder_aliases[row_id] = _orca_folder_agent_id(wid, pane_key)
                    row = {
                        'id': row_id,
                        'who': 'agent',
                        'project': _folder_text(tree.get('repo'), 100),
                        'where': _folder_text(tree.get('displayName'), 160) or _folder_text(_where(raw_path), 160),
                        'agent': ps_agent,
                        'model': '', 'effort': '',
                        'state': _folder_text(agent.get('state'), 40) or 'unknown',
                        'source': 'Orca worktree activity',
                        'path': _folder_text(_where(raw_path), 160),
                        'tab_title': _folder_text(agent.get('conversationName'), 120),
                        'assigned_role': 'worker', 'unparented': True, 'model_source': 'no launch record',
                    }
                    if (local_pane and tree.get('terminalVerdict') == 'live' and agent.get('hasLivePty') is True
                            and (wid, pane_key) in folder_states and _tab_role(row) in ('analyst', 'designer', 'scout')):
                        row['_observed_tab_role'] = _tab_role(row)
                        # The role/route prefix is display evidence for this pane. The topic is free text.
                        prefix = re.split(r'\s+[·│|]\s+', row['tab_title'], maxsplit=2)
                        model, effort = _parse_title_route(prefix[1]) if len(prefix) >= 2 else ('', '')
                        if model and ce_agents.is_agent(ps_agent):
                            row['_observed_tab_route'] = {
                                'agent': ce_agents.normalize(ps_agent), 'model': model, 'effort': effort,
                            }
                    out.append(row)
                else:
                    pane_valid = isinstance(pane_key, str) and bool(pane_key) and _is_valid_utf8(pane_key)
                    if path_utf8 and (pane_valid or not isinstance(pane_key, str) or not pane_key):
                        row_id = _orca_agent_id(raw_path, pane_key if pane_valid else index)
                    else:
                        row_id = _orca_agent_id('ps', f'{tree_index}:{index}')
                    target = role_neighbours if standing else out
                    target.append({'id': row_id,
                                'who': 'coordinator' if raw_path in pods else 'agent',
                                'project': _utf8_line(tree.get('repo'), 100),
                                'where': _utf8_line(tree.get('displayName'), 160) or display_path,
                                'agent': ps_agent, 'model': '', 'effort': '',
                                'state': _utf8_line(agent.get('state'), 40) or 'unknown', 'source': 'Orca worktree activity',
                                'path': display_path, 'tab_title': _utf8_line(agent.get('conversationName'), 120)})
    except Exception as error:
        if gaps is not None:
            gaps.append('Orca worktree activity unavailable: ' + type(error).__name__)
    return out


# The role a tab's own Orca title proves, as OS and Pod name worker tabs ("Coordinator", "Analyst · topic",
# "Designer · topic · opus/high", "Reviewer (deep) │ ...").
# only a title that starts with one of these words (with optional parenthesized modifier) proves one.
TAB_ROLE = re.compile(
    r'(Coordinator|Analyst|Designer|Builder|Implementer|Reviewer|Scout|Challenger|Tester)'
    r'(?:\s*\([^)\n]{1,24}\))?'
    r'(?:\Z|\s[·│|]\s)'
)


def _tab_role(row):
    """An Orca tab's proven role: the word its title starts with, else coordinator when a Pod objective binds its
    worktree (the board's `who`), else '' (the page then says Agent)."""
    found = TAB_ROLE.match(_text(row.get('tab_title')))
    if found:
        return found[1].lower()
    return 'coordinator' if row.get('who') == 'coordinator' else ''


def _tab(orca, worktree, agent):
    """A role's own tab in Orca's worktree activity, found only by the role's recorded agent (never another
    provider's tab): its state; 'unknown' when several match; 'absent' only when a complete local reading (not cut
    short, every host read) has no such agent and no unverifiable terminal in that worktree; else ''."""
    from ce_admin_fam_pod import complete_local_scope
    if orca is None or not isinstance(worktree, str) or not worktree or not agent:
        return ''
    raw_trees = orca.get('worktrees')
    trees = [tree for tree in _list(raw_trees) if isinstance(tree, dict) and tree.get('path') == worktree]
    found = [a for tree in trees for a in _list(tree.get('agents')) if isinstance(a, dict) and a.get('agentType') == agent]
    if found:
        return (_utf8_line(found[0].get('state'), 40) or 'unknown') if len(found) == 1 else 'unknown'
    complete = (isinstance(raw_trees, list) and all(isinstance(tree, dict) for tree in raw_trees)
                and orca.get('truncated') is False and complete_local_scope(orca.get('hostScope'))
                and all(type(tree.get('unverifiableTerminalCount')) is int and tree['unverifiableTerminalCount'] == 0
                        for tree in trees))
    return 'absent' if complete else ''


# ---------- the hand-kept state: j3w1's steps ----------

def _rename_noreplace(directory: Path, src_name: str, dst_name: str) -> None:
    """Atomically rename src_name to dst_name without replacing an existing file, then sync the parent directory."""
    rename = getattr(ctypes.CDLL(None, use_errno=True), 'renameat2', None)
    if rename is None:
        raise OSError(errno.ENOSYS, os.strerror(errno.ENOSYS))
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    dfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        if rename(dfd, os.fsencode(src_name), dfd, os.fsencode(dst_name), _RENAME_NOREPLACE):
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err), str(directory / src_name), None, str(directory / dst_name))
        os.fsync(dfd)
    finally:
        os.close(dfd)


class Board:
    """One private root file beside the other admin records, changed under the store lock and written atomically."""

    def __init__(self, store, *, clock=time.time):
        self.store, self.clock = store, clock
        self.path = store.root / 'board.json'

    def _quarantine_path(self, schema):
        if not isinstance(schema, str) or '..' in schema or not BOARD_SCHEMA.fullmatch(schema):
            raise Refused('The board file is malformed; nothing was changed.')
        name = 'board.json.' + schema.replace('/', '-') + '.bak'
        target = self.path.parent / name
        if target.parent != self.path.parent or target.name != name:
            raise Refused('The board file is malformed; nothing was changed.')
        return target

    def _quarantine(self, schema):
        backup = self._quarantine_path(schema)
        try:
            _rename_noreplace(self.path.parent, self.path.name, backup.name)
        except FileExistsError:
            raise Refused('Board backup ' + backup.name + ' already exists; refusing to overwrite it. '
                          'Nothing was changed.') from None

    def _read(self, *, locked=False, wait=True):
        try:
            info = self.path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != self.store.root.stat().st_uid:
                raise Refused('The board file must be a private service-owned file; nothing was changed.')
            value = st.read_json(self.path)
        except FileNotFoundError:
            return {'schema': SCHEMA, 'steps': []}
        if not isinstance(value, dict) or not isinstance(value.get('schema'), str):
            raise Refused('The board file is malformed; nothing was changed.')
        if value['schema'] != SCHEMA:
            self._quarantine_path(value['schema'])
            if not locked:
                try:
                    with self.store.lock(_blocking=wait):
                        return self._read(locked=True)
                except st.LockBusy:
                    return {'schema': SCHEMA, 'steps': []}
            self._quarantine(value['schema'])
            return {'schema': SCHEMA, 'steps': []}
        if set(value) != {'schema', 'steps'} or not isinstance(value['steps'], list):
            raise Refused('The board file is malformed; nothing was changed.')
        seen_ids = set()
        for step in value['steps']:
            if not isinstance(step, dict):
                raise Refused('The board file is malformed; nothing was changed.')
            step_status = step.get('status')
            if not isinstance(step_status, str) or step_status not in STORED_STEP_STATUSES:
                raise Refused('The board file is malformed; nothing was changed.')
            required = STORED_STEP_REQUIRED if step_status == 'open' else STORED_STEP_SETTLED_REQUIRED
            allowed = STORED_STEP_OPEN_ALLOWED if step_status == 'open' else STORED_STEP_ALLOWED
            if (not required <= set(step) <= allowed
                    or not isinstance(step['id'], str) or not STEP_ID.fullmatch(step['id'])
                    or step['id'] in seen_ids
                    or any(not isinstance(step[k], str) or step_parts._has_surrogate(step[k])
                           for k in STORED_STEP_STRINGS if k in step)
                    or any(step_parts._is_blank(step[k]) for k in STORED_STEP_NONBLANK)
                    or _step_timestamp(step['created']) is None
                    or ('updated' in step and _step_timestamp(step['updated']) is None)
                    or (step_status == 'open' and step['closed'] != '')
                    or (step_status != 'open' and (_step_timestamp(step['closed']) is None
                                                   or step_parts._is_blank(step['closed_by'])))
                    or ('release' in step and status._hex(step['release'], 40) is None)):
                raise Refused('The board file is malformed; nothing was changed.')
            try:
                step_parts.validate_parts(step['parts'])
            except Refused:
                raise Refused('The board file is malformed; nothing was changed.') from None
            seen_ids.add(step['id'])
        return {'schema': SCHEMA, 'steps': value['steps']}

    def read(self, *, wait=True):
        if wait:
            with self.store.lock():
                return self._read(locked=True)
        # The only writers replace this complete file atomically under the store lock; a schema mismatch tries once
        # without blocking and defers quarantine until a lock-available read or write.
        return self._read(locked=False, wait=False)

    def change(self, mutate):
        with self.store.lock():
            value = self._read(locked=True)
            result = mutate(value)
            if result[0] == 'unchanged':
                return result
            now = self.clock()
            # Retention of settled history only: an open step is never dropped or replaced to make room.
            settled = sorted((s for s in value['steps'] if s['status'] != 'open'
                              and now - _step_timestamp(s['closed']).timestamp() <= KEEP_SECONDS),
                             key=lambda s: _step_timestamp(s['closed']), reverse=True)[:KEEP_SETTLED]
            value['steps'] = [s for s in value['steps'] if s['status'] == 'open' or s in settled]
            st.write_atomic(self.path, st.canonical(value))
            return result


def _single(value, key, *, required=True):
    if value in (None, '') and not required:
        return ''
    limit = LIMITS[key]
    if (not isinstance(value, str) or step_parts._is_blank(value) or len(value) > limit
            or any(ord(ch) < 32 or ord(ch) == 127 or ch in step_parts._LINE_SEPARATORS
                   or 0xD800 <= ord(ch) <= 0xDFFF for ch in value)):
        raise Refused(key + ' must be one line of 1 to ' + str(limit) + ' characters.')
    return ' '.join(value.split())


def _no_secret(*texts):
    from ce_redact import credential_literals
    found = credential_literals('\n'.join(texts))
    if found:
        raise Refused('This looks like it holds ' + ', '.join(found) + '; the board never carries a secret: name where '
                      'it comes from (omctl secrets ...), never the value. Nothing was recorded.')


def _step(spec, by):
    if not isinstance(spec, dict) or not {'id', 'title', 'why', 'parts'} <= set(spec) <= {*CONTENT, 'id'}:
        raise Refused('A step has id, title, why and parts, and optionally expect, from and release. '
                      'Nothing was recorded.')
    ident = spec['id']
    if not isinstance(ident, str) or not STEP_ID.fullmatch(ident):
        raise Refused('A step id is 1 to 64 of a-z, 0-9, ., _ and -, and starts with a letter or digit.')
    parts = step_parts.validate_parts(
        spec['parts'],
        count_message='A step needs 1 to ' + str(PARTS) + ' typed parts (instruction, command or prompt). '
                      'Nothing was recorded.',
    )
    step = {'id': ident, 'title': _single(spec['title'], 'title'), 'why': _single(spec['why'], 'why'),
            'parts': parts,
            'expect': _single(spec.get('expect'), 'expect', required=False),
            'from': _single(spec.get('from') or by, 'from'), 'by': by}
    if 'release' in spec:
        release = status._hex(spec['release'], 40)
        if release is None:
            raise Refused('A step release must be the full release commit (40 lowercase hexadecimal digits).')
        step['release'] = release
    _no_secret(ident, step['title'], step['why'], step['expect'], step['from'])
    return step


def _bounded(row):
    """The whole step as the board sends it (its lifecycle fields and display source included) fits STEP_BYTES."""
    if len(json.dumps(dict(row, source='step')).encode()) > STEP_BYTES:
        raise Refused('A step is at most ' + str(STEP_BYTES) + ' bytes as OS sends it, with its times, status and '
                      'note (each non-ASCII character counts six); shorten it. Nothing was changed.')
    return row


def writer(admin, req, who, peer):
    """Over the socket only the Director's verified tab writes (the typed callers' role-sender check). A process
    outside Orca may be j3w1 or one of j3w1's confined units (a Hermes task): it only reads; j3w1 writes with sudo
    (owner_change)."""
    if who.get('kind') != 'orca-question':
        raise Refused('j3w1 writes the board with sudo from their own SSH session; any other process outside Orca '
                      'only reads it. Nothing was changed.')
    from ce_admin_callers import CallerFlow as Flow, _role_sender
    refusal = ('Over this socket only the Director, in its own tab, writes the board; j3w1 uses sudo from their own '
               'SSH session, and a lead mails the Director or asks j3w1 with omctl tasks ask. Nothing was changed.')
    try:
        current = _role_sender(Flow(admin), {'sender': req.get('sender')}, peer)
    except Refused as error:
        raise Refused(refusal + ' (' + str(error)[:120] + ')') from None
    if current.get('role') != 'director':
        raise Refused(refusal)
    return 'Director'


def owner_change(admin, req, *, now):
    """j3w1's write, in process as root after OS's owner principal (sudo from the active SSH login session,
    ce_admin.owner_principal): the proof `tasks yolo default` and the other owner commands use."""
    import ce_admin
    try:
        ce_admin.owner_principal()
    except ce_admin.Refusal as error:
        raise Refused(str(error)[:300]) from None
    try:
        if req.get('op') == 'board.step':
            return _step_change(admin, req, 'j3w1', now)
    except Refused:
        raise
    except (ValueError, KeyError, TypeError) as error:
        raise Refused('Malformed board request: ' + str(error)[:200]) from None
    raise Refused('Unknown board operation.')


def _safe_step_note(value):
    raw = str(value or '')
    _no_secret(raw)
    body = ' '.join(raw.split())
    if len(body) > LIMITS['note']:
        body = body[:LIMITS['note'] - 1].rstrip() + '…'
    note = _single(body, 'note')
    _no_secret(note)
    return note


def _normalize_owner_command_argv(command_argv):
    if not isinstance(command_argv, (list, tuple)) or not command_argv:
        return None
    if not all(isinstance(token, str) for token in command_argv):
        return None
    tokens = list(command_argv)
    if tokens[0] in ('omctl', '/usr/local/bin/omctl'):
        tokens = tokens[1:]
    return tuple(tokens) if tokens else None


def _parse_owner_command_part(value):
    """Parse one single-line omctl command part into (request_id_or_None, args_tuple), or None."""
    if not isinstance(value, str):
        return None
    stripped = step_parts._strip_ws(value)
    if not stripped or '\n' in stripped or '\r' in stripped:
        return None
    try:
        tokens = shlex.split(stripped, posix=True)
    except ValueError:
        return None
    if not tokens:
        return None
    if tokens[0] in ('sudo', '/usr/bin/sudo'):
        tokens = tokens[1:]
        if not tokens:
            return None
    if tokens[0] not in ('omctl', '/usr/local/bin/omctl'):
        return None
    rest = tokens[1:]
    if not rest:
        return None
    part_request = None
    if rest[0] == '--for-request':
        if len(rest) < 3 or rest[1].startswith('-'):
            return None
        part_request = rest[1]
        rest = rest[2:]
    return (part_request, tuple(rest)) if rest else None


def _owner_command_step(steps, args, request_id=None):
    """The one open step and command part that these arguments match, as (step, part index, part count), or None."""
    matches = []
    for step in steps:
        if step['status'] != 'open':
            continue
        commands = [_parse_owner_command_part(part['text']) for part in step['parts'] if part['kind'] == 'command']
        matches += [(step, idx, len(commands)) for idx, parsed in enumerate(commands)
                    if parsed and parsed[1] == args and parsed[0] in (None, request_id)]
    return matches[0] if len(matches) == 1 else None


def owner_command_has_step(store, command_argv):
    """Whether this plain command would settle a step; read without waiting for the store."""
    args = _normalize_owner_command_argv(command_argv)
    return bool(args and _owner_command_step(Board(store).read(wait=False)['steps'], args))


def apply_owner_command_result(store, *, command_argv, exit_status, receipt, now, request_id=None, by='j3w1'):
    """Apply the result of j3w1's own command to the uniquely matching open Workboard step (#881, #1355)."""
    executed_args = _normalize_owner_command_argv(command_argv)
    if executed_args is None or type(exit_status) is not int:
        return {'ok': True, 'change': 'unchanged', 'step': None}

    def update(value):
        found = _owner_command_step(value['steps'], executed_args, request_id)
        if found is None:
            return 'unchanged', None
        step, part_idx, total_commands = found
        if exit_status == 0 and part_idx == total_commands - 1:
            note = _safe_step_note(receipt)
            step.update(_bounded(dict(step, status='done', closed=_iso(now), note=note, closed_by=by)))
            return 'done', step
        raw_note = f'Command {part_idx + 1}/{total_commands}: {receipt}' if total_commands > 1 else receipt
        note = _safe_step_note(raw_note)
        step.update(_bounded(dict(step, updated=_iso(now), note=note)))
        return 'updated', step

    change, row = Board(store, clock=lambda: now).change(update)
    return {'ok': True, 'change': change, 'step': row}


def _step_change(admin, req, by, now):
    action = req.get('action')
    if action == 'add':
        c.checked_keys(req, {'v', 'op', 'action', 'sender', 'step'})
        step = _step(req['step'], by)

        def add(value):
            old = next((s for s in value['steps'] if s['id'] == step['id']), None)
            if old is not None:
                if old['status'] != 'open':
                    raise Refused('Step ' + step['id'] + ' is already ' + old['status'] + '; add it under a new id.')
                if 'release' in old:
                    if step.setdefault('release', old['release']) != old['release']:
                        raise Refused('Step ' + step['id'] + ' is bound to a different release. Use a new step id.')
                if all(old.get(k) == step.get(k) for k in CONTENT):
                    return 'unchanged', old
                old.update(_bounded(dict(old, **step, updated=_iso(now))))
                return 'replaced', old
            if sum(s['status'] == 'open' for s in value['steps']) >= OPEN_STEPS:
                raise Refused('The board holds ' + str(OPEN_STEPS) + ' open steps, its cap; make room first with '
                              'omctl tasks board step done ID or omctl tasks board step drop ID. Nothing was '
                              'changed.')
            row = _bounded(dict(step, created=_iso(now), status='open', closed='', note=''))
            value['steps'].append(row)
            return 'added', row
        change, row = Board(admin.store, clock=lambda: now).change(add)
        return {'ok': True, 'change': change, 'step': row}
    if action in ('done', 'drop'):
        c.checked_keys(req, {'v', 'op', 'action', 'sender', 'id'}, {'note'})
        ident, note = req['id'], _single(req.get('note'), 'note', required=False)
        _no_secret(str(ident), note)
        target = 'done' if action == 'done' else 'dropped'

        def settle(value):
            old = next((s for s in value['steps'] if s['id'] == ident), None)
            if old is None:
                raise Refused('No step ' + line(ident, 64) + ' is on the board.')
            if old['status'] == target:
                return 'unchanged', old
            if old['status'] != 'open':
                raise Refused('Step ' + ident + ' is already ' + old['status'] + '.')
            old.update(_bounded(dict(old, status=target, closed=_iso(now), note=note, closed_by=by)))
            return target, old
        change, row = Board(admin.store, clock=lambda: now).change(settle)
        return {'ok': True, 'change': change, 'step': row}
    raise Refused('Unknown board step action.')


# ---------- the view: cached rows and j3w1's steps ----------

def _cached(admin):
    try:
        row = st.read_json(admin.store.root.parent / 'monitor' / 'om-status.json')
        found, at = row['board'], row['generated_at']
        if not isinstance(found, dict) or not _bounded_dated(at, upper=10**11):
            raise ValueError('Invalid generated board')
        return found, at
    except (OSError, ValueError, KeyError, TypeError, st.StoreError):
        return {}, None


def _recent_pod_inventory(path):
    """A boot-time stamp followed by Pod's bounded, strictly parsed inventory."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, 'rb') as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                return None
            stamp = file.readline(21)
            if not stamp.endswith(b'\n') or not stamp[:-1].isdigit():
                return None
            started = int(stamp)
            if not 0 <= boottime_ns() - started < POD_REUSE_NS:
                return None
            rows = pod_reads.objectives(0, file.read(pod_reads.LIMIT + 1))
        if 0 <= boottime_ns() - started < POD_REUSE_NS and not any(row.problem for row in rows):
            return rows
    except (OSError, ValueError):
        return None
    return None


def _pod_inventory():
    """Share a complete Pod read across owner-request processes, with one producer and no lock wait."""
    from ce_admin_fam_pod import Native

    path = POD_RUNTIME / 'board-pod-inventory'
    recent = _recent_pod_inventory(path)
    if recent is not None:
        return recent
    with c.lock(str(path.with_suffix('.lock')), timeout=0):
        recent = _recent_pod_inventory(path)
        if recent is not None:
            return recent
        path.unlink(missing_ok=True)
        started = boottime_ns()
        rows = Native(c.DEV_HOST).pod_objectives(timeout=5)
        # Pod can report an unreadable log. Keep the existing lookup behavior for that reading and retry next time.
        payload = None
        if not any(row.problem for row in rows):
            report = []
            for row in rows:
                item = {field: getattr(row, field) for field in pod_reads.FIELDS}
                item['unaccepted'] = [dict(zip(('assignment', 'task', 'dispatch'), entry, strict=True))
                                      for entry in row.unaccepted]
                report.append(item)
            payload = st.canonical({'schema': pod_reads.SCHEMA, 'objectives': report})
            rows = pod_reads.objectives(0, payload)
        if not 0 <= boottime_ns() - started < POD_REUSE_NS:
            raise ValueError('Pod inventory expired')
        if payload is not None:
            st.write_atomic(path, str(started).encode() + b'\n' + payload)
        return rows


def _pod_work_ref(ident):
    if ROW_ID.fullmatch(ident):
        repo, number = ident.rsplit('#', 1)
        return c.OWNER + '/' + repo, 'issue-' + number
    if ident.startswith('pod:'):
        repo, _, objective = ident[4:].rpartition('/')
        if pod_reads.NAME.fullmatch(objective) and (pod_reads.SLUG.fullmatch(repo) or pod_reads.NAME.fullmatch(repo)):
            qualified = repo if '/' in repo else c.OWNER + '/' + repo.removeprefix(c.OWNER + '--')
            return qualified, objective
    return None


def _pending_pod_runs(work, gaps, read, now=None, *, page=False, on_cleanup_unknown=None):
    """Refresh cached unbound objectives from Pod's own list without changing the monitor snapshot."""
    from ce_hermes_broker import ReadCleanupUnknown
    from ce_pod_reads import Row, key, listed, match

    pending = [(row, *ref) for row in work if row['lane'] == 'paused' and (ref := _pod_work_ref(row['id']))]
    if not pending:
        return
    # Stage late Run bindings until every lookup and projection has finished.
    updates, overlay_gaps, proved = [], [], {}
    notice = 'Pod: could not refresh pending Run bindings'
    try:
        live = _pod_inventory()
        if not isinstance(live, list) or any(not isinstance(row, Row) for row in live):
            raise ValueError('Unknown Pod inventory shape')
        partial = any(row.problem for row in live)
        unseen = set()
        # Only a complete inventory can withdraw the cached queue membership of a Work row.
        if not partial:
            active = {(key(row.repository), row.objective) for row in live}
            unseen = active.copy()
            for row in work:
                if row.get('pod_objective') is not True or not (ref := _pod_work_ref(row['id'])):
                    continue
                binding = (key(ref[0]), ref[1])
                if binding in active:
                    unseen.discard(binding)
                else:
                    row.pop('pod_objective')
                    row.pop('pod_hold', None)
        if not live:
            return
        notice = 'Pod: could not verify pending Run bindings'
        from contextlib import nullcontext
        from ce_admin_store import admission_budget

        with admission_budget(seconds=.05) if page else nullcontext():
            tasks = _work_bindings(read, overlay_gaps)
            work_status, _ = _work_status(
                read, overlay_gaps, proved=proved,
                is_halted=lambda: bool(getattr(read, '_native_halted', False)),
                on_cleanup_unknown=on_cleanup_unknown,
            )
        for row, repository, objective in pending:
            current = match(live, repository=repository, objective=objective)
            if not current or not current.run:
                continue
            if (match(listed(live, repository), repository=repository, worktree=current.worktree) != current
                    or match(live, repository=repository, run=current.run) != current):
                continue
            task = tasks.get((key(repository), current.worktree, current.run, current.objective))
            item = _pod_item(current)
            placement = _pod_work_row(current, task, work_status, time.time() if now is None else now,
                                      item=item, proved=proved)
            if item:
                placement['pod_objective'] = True
                unseen.discard((key(repository), objective))
                if item['id'] in proved:
                    placement['holder'] = 'Coordinator'
            updates.append((row, dict(row, **placement)))
    except ReadCleanupUnknown as error:
        if on_cleanup_unknown is not None:
            on_cleanup_unknown(error)
        elif hasattr(read, '_mark_cleanup_unknown'):
            read._mark_cleanup_unknown(error)
        else:
            read._native_halted = True
        if notice not in gaps:
            gaps.append(notice)
        return
    except Exception:
        if notice not in gaps:
            gaps.append(notice)
        return
    for row, replacement in updates:
        row.update(replacement)
    gaps.extend(overlay_gaps)
    if partial:
        gaps.append('Pod: pending Run inventory is partial')
    elif unseen:
        gaps.append('Pod: some objectives may be missing from this Board read')


def _wire(value, *, field='board', compact=False):
    """The bytes ce_peer.send_json puts on the owner-request socket for this board reply: json.dumps with its
    defaults and a newline. Resident HTTP uses the same escaping, compact separators and no newline."""
    envelope = {'ok': True, field: value}
    if compact:
        return len(json.dumps(envelope, separators=(',', ':')).encode())
    return len((json.dumps(envelope) + '\n').encode())


def _fit(out, names, note, *, nested=None, limit=None):
    """Cut rows from the end of each named list, in order, until the reply fits; note(counts) records what went."""
    limit = REPLY_BYTES if limit is None else limit
    cut = dict.fromkeys(names, 0)
    for name in names:
        rows = nested[name] if nested and name in nested else out[name]
        while _wire(out) > limit and rows:
            rows.pop()
            cut[name] += 1
            note(cut)
    return out


def _fit_release_history(out, release, limit):
    """Give existing board rows priority over historical entries when fitting the reply."""
    excess = _wire(out) - limit
    gaps = release['gaps']
    page_gaps = out['build'][0]['gaps']
    sections = [('Release notes', release['notes'], 'entries', 1)]
    sections += [(host.title() + ' install history', release['history'][host], 'receipts', 0)
                 for host in RELEASE_HOSTS]
    for label, rows, kind, keep in sections:
        if excess <= 0:
            break
        if len(rows) <= keep:
            continue
        count = 0
        # Each pop removes the dumped row plus its comma and space when another row remains.
        while len(rows) > keep:
            excess -= len(json.dumps(rows.pop())) + (2 if rows else 0)
            count += 1
            message = f'{label}: {count} {kind} omitted to fit the reply'
            notice_bytes = 2 * len(json.dumps(message)) + (2 if gaps else 0) + (2 if page_gaps else 0)
            if excess + notice_bytes <= 0:
                break
        gaps.append(message)
        page_gaps.append(message)
        excess += notice_bytes


def _view_role_evidence(rows, now, *, stale):
    evidence = []
    for row in _list(rows)[:ROLE_EVIDENCE_MAX]:
        if isinstance(row, dict) and row.get('configured_state') != 'retired':
            holder = _unknown_holder()
            if not stale:
                holder.update(status._dict(row.get('holder')))
                route_at, until = holder['route_at'], holder['route_fresh_until']
                if not status._dated(route_at) or not status._dated(until) or not route_at <= now <= until:
                    holder.update(route=None, route_at=None, route_source=None, route_fresh_until=None)
            evidence.append(dict(row, holder=holder))
    return evidence


def _pick_timeline_segment(active):
    """Resolve overlapping candidate intervals by deterministic source and hold precedence.

    Precedence:
    1. Explicit `report` hold (`blocked`, `needs-you`, `failed`) beats all other sources.
    2. Coordinator sources (`report`, `orca`) beat `pod` > `work-record` > `operation`.
       Between `report` and `orca`, `report` wins unless `orca` is strictly newer with a
       different state than an open-ended non-hold `report`.
    3. Within `pod`, `in-review` beats `working`, then earlier dispatch start, then assignment id.
    """
    holds = [seg for seg in active if seg['source'] == 'report' and seg['state'] in _TIMELINE_HOLD_STATES]
    if holds:
        return max(holds, key=lambda s: s['_began'])
    reports = [seg for seg in active if seg['source'] == 'report']
    orcas = [seg for seg in active if seg['source'] == 'orca']
    if reports or orcas:
        rep = max(reports, key=lambda s: s['_began']) if reports else None
        orc = max(orcas, key=lambda s: s['_began']) if orcas else None
        if rep is not None and orc is not None:
            if orc['_began'] > rep['_began'] and orc['state'] != rep['state'] and rep['_open_ended']:
                return orc
            return rep
        return rep if rep is not None else orc
    pods = [seg for seg in active if seg['source'] == 'pod']
    if pods:
        return max(pods, key=lambda s: (_TIMELINE_POD_STATE_RANK.get(s['state'], 0),
                                        -s['_began'], s.get('assignment', '')))
    works = [seg for seg in active if seg['source'] == 'work-record']
    if works:
        return max(works, key=lambda s: s['_began'])
    return max(active, key=lambda s: s['_began'])


def _timeline_segments(entry, observed, *, window_start=None):
    """Project dated state segments (China time) from verified transitions and Pod chronology.

    Never promotes `observation` events to exact starts and never fabricates spans for absent,
    future, malformed or unbound data. Active states run open-ended through `observed` (or the
    item's dated close time if earlier). Overlapping sources resolve via `_pick_timeline_segment`.
    When `window_start` is omitted, clips to today's China midnight.
    """
    from ce_shared_fmt import AGENT_STATES

    if not isinstance(entry, dict) or not status._dated(observed):
        return []
    raw_events = entry.get('events', [])
    if not isinstance(raw_events, list):
        return []
    raw_assignments = entry.get('assignments')
    if raw_assignments is not None and not isinstance(raw_assignments, list):
        return []

    if window_start is not None:
        if not status._dated(window_start) or window_start >= observed:
            return []
        start = float(window_start)
    else:
        stamp = dt.datetime.fromtimestamp(observed, CHINA)
        start = stamp.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

    close_times = []
    valid_events = []
    for ev in raw_events:
        if not isinstance(ev, dict):
            continue
        at = _seconds(ev.get('at'))
        if at is None or not _bounded_dated(at, upper=observed):
            continue
        valid_events.append((at, ev))
        if ev.get('source') in ('github', 'step') and ev.get('kind') in ('closed', 'done', 'dropped'):
            close_times.append(at)
    close_times.sort()

    def cutoff_after(began):
        for close_at in close_times:
            if close_at >= began:
                return min(observed, close_at), close_at > observed
        return observed, True

    candidates = []

    def add_candidate(began, end, *, state, source, open_ended=False, basis=None, assignment=None, text=None):
        if not (status._dated(began) and status._dated(end)):
            return
        seg_start = max(start, began)
        if not (seg_start < end <= observed):
            return
        candidates.append({
            '_began': began,
            '_seg_start': seg_start,
            '_end': end,
            '_open_ended': bool(open_ended and end == observed),
            'state': state,
            'source': source,
            'basis': basis,
            'assignment': assignment,
            'text': text or {},
        })

    if entry.get('binding_unavailable') is False:
        # 1. Explicit coordinator report transitions (never promote observations to exact starts).
        rep_all = sorted(
            [(at, ev) for at, ev in valid_events
             if ev.get('source') == 'report' and ev.get('kind') in ('transition', 'observation')
             and isinstance(ev.get('state'), str) and ev['state'] in (*AGENT_STATES, 'unknown')],
            key=lambda pair: pair[0],
        )
        rep_transitions = [(at, ev) for at, ev in rep_all if ev['kind'] == 'transition']
        for idx, (began, left) in enumerate(rep_transitions):
            state = left['state']
            if state not in _TIMELINE_REPORT_ACTIVE:
                continue
            text = _report_text(left)
            if idx + 1 < len(rep_transitions):
                next_end, next_open = rep_transitions[idx + 1][0], False
            else:
                next_end, next_open = cutoff_after(began)
            contradict = next(
                (obs_at for obs_at, obs in rep_all
                 if obs['kind'] == 'observation' and began < obs_at < next_end and obs['state'] != state),
                None,
            )
            if contradict is not None:
                end, open_ended = contradict, False
            else:
                end, open_ended = next_end, next_open
            add_candidate(began, end, state=state, source='report', open_ended=open_ended, text=text)

        # 2. Verified Orca coordinator pane stateStartedAt transitions.
        orca_transitions = sorted(
            [(at, ev) for at, ev in valid_events
             if ev.get('source') == 'orca' and ev.get('kind') == 'transition'
             and isinstance(ev.get('state'), str) and ev['state'] in _TIMELINE_ORCA_ACTIVE],
            key=lambda pair: pair[0],
        )
        for idx, (began, left) in enumerate(orca_transitions):
            if idx + 1 < len(orca_transitions):
                end, open_ended = orca_transitions[idx + 1][0], False
            else:
                end, open_ended = cutoff_after(began)
            add_candidate(began, end, state=left['state'], source='orca', open_ended=open_ended)

        # 3. Work-record transitions (only kind == 'transition', never 'observation').
        work_transitions = sorted(
            [(at, ev) for at, ev in valid_events
             if ev.get('source') == 'work-record' and ev.get('kind') == 'transition'
             and isinstance(ev.get('state'), str) and ev['state']],
            key=lambda pair: pair[0],
        )
        for idx, (began, left) in enumerate(work_transitions):
            state = left['state']
            if state not in _TIMELINE_WORK_ACTIVE:
                continue
            if idx + 1 < len(work_transitions):
                end, open_ended = work_transitions[idx + 1][0], False
            else:
                end, open_ended = cutoff_after(began)
            add_candidate(began, end, state=state, source='work-record', open_ended=open_ended)

        # 4. Operation history transitions (terminal operation states close prior runs, never open new ones).
        op_events = sorted(
            [(at, ev) for at, ev in valid_events
             if ev.get('source') == 'operation' and ev.get('kind') in ('transition', 'settled')
             and isinstance(ev.get('state'), str) and ev['state'] in st.STATES],
            key=lambda pair: pair[0],
        )
        for idx, (began, left) in enumerate(op_events):
            state = left['state']
            if left['kind'] != 'transition' or state not in _TIMELINE_OPERATION_ACTIVE:
                continue
            if idx + 1 < len(op_events):
                end, open_ended = op_events[idx + 1][0], False
            else:
                end, open_ended = cutoff_after(began)
            add_candidate(began, end, state=state, source='operation', open_ended=open_ended)

    # 5. Verified Pod assignment chronology (independent of coordinator pane/report binding).
    for item in raw_assignments or ():
        if not isinstance(item, dict):
            continue
        aid = item.get('assignment')
        role = item.get('role')
        state = item.get('state')
        active = item.get('active')
        if (not isinstance(aid, str) or not pod_reads.ASSIGNMENT_ID.fullmatch(aid)
                or role not in _TIMELINE_ASSIGNMENT_ROLES
                or state != _TIMELINE_ASSIGNMENT_ROLES[role]
                or type(active) is not bool):
            continue
        raw_dispatched, raw_accepted = item.get('dispatched_at'), item.get('accepted_at')
        if raw_dispatched is None:
            continue
        dispatched = _seconds(raw_dispatched) if isinstance(raw_dispatched, str) else None
        if dispatched is None or not _bounded_dated(dispatched, upper=observed):
            continue
        if active:
            if raw_accepted is not None:
                continue
            end, open_ended = cutoff_after(dispatched)
            add_candidate(dispatched, end, state=state, source='pod', open_ended=open_ended,
                          basis='dispatch', assignment=aid)
        else:
            accepted = _seconds(raw_accepted) if isinstance(raw_accepted, str) else None
            if accepted is None or not _bounded_dated(accepted, upper=observed) or dispatched >= accepted:
                continue
            add_candidate(dispatched, accepted, state=state, source='pod', open_ended=False,
                          basis='dispatch', assignment=aid)

    if not candidates:
        return []

    points = sorted({pt for seg in candidates for pt in (seg['_seg_start'], seg['_end'])})
    merged = []
    for a, b in zip(points, points[1:]):
        if a >= b:
            continue
        covering = [seg for seg in candidates if seg['_seg_start'] <= a and seg['_end'] >= b]
        if not covering:
            continue
        winner = _pick_timeline_segment(covering)
        key_tuple = (
            winner['state'], winner['source'], winner['basis'], winner['assignment'],
            winner['text'].get('reason'), winner['text'].get('blocker'), winner['text'].get('next_step'),
        )
        if merged and merged[-1]['_key'] == key_tuple and merged[-1]['_end'] == a:
            merged[-1]['_end'] = b
            merged[-1]['_open_ended'] = bool(winner['_open_ended'] and b == observed)
        else:
            merged.append({
                '_key': key_tuple,
                '_start': a,
                '_end': b,
                '_started_before_day': a == start and winner['_began'] < start,
                '_open_ended': bool(winner['_open_ended'] and b == observed),
                'state': winner['state'],
                'source': winner['source'],
                'basis': winner['basis'],
                'assignment': winner['assignment'],
                'text': winner['text'],
            })

    segments = []
    for seg in merged:
        out = {
            'start_at': _iso(seg['_start']),
            'end_at': _iso(seg['_end']),
            'state': seg['state'],
            'source': seg['source'],
            'started_before_day': seg['_started_before_day'],
        }
        if seg['_open_ended']:
            out['open_ended'] = True
        if seg['basis']:
            out['basis'] = seg['basis']
        if seg['assignment']:
            out['assignment'] = seg['assignment']
        if seg['source'] == 'report':
            out.update(seg['text'])
        segments.append(out)
    return segments


def _view_holder_routes(work, roles):
    by_work = {}
    for row in roles:
        key = row.get('work_id') or row.get('id')
        if isinstance(key, str) and key:
            by_work[key] = None if key in by_work else row
    result = []
    for row in work:
        proven = by_work.get(row['id'])
        holder = status._dict(proven.get('holder')) if proven and proven.get('project') == row['repo'] else {}
        route = _typed_route(holder.get('route'))
        if (row.get('holder') and holder.get('presence') == 'connected' and route
                and route['agent'] == holder.get('agent') and holder.get('route_source')):
            row = dict(row, holder_route=' / '.join(route[key] for key in ('agent', 'model', 'effort')),
                       route_gap='', holder_route_source=holder['route_source'])
        result.append(row)
    return result


def _view_timeline(value, work, *, stale, observed=None):
    stored = status._dict(value)
    work_history = status._dict(stored.get('work'))
    history = {}
    for row in work:
        ident = row['id']
        entry = work_history.get(ident)
        if not isinstance(entry, dict):
            continue
        has_task_binding = 'task_worktree' in entry
        if stale:
            raw_events = _list(entry.get('events'))
            events = [
                e for e in raw_events
                if isinstance(e, dict) and e.get('source') not in ('report', 'work-record', 'orca')
            ]
            binding = (bool(entry.get('binding_unavailable'))
                       or ('events' in entry and not isinstance(entry['events'], list))
                       or len(events) != len(raw_events))
            updated = dict(entry, events=events, binding_unavailable=binding)
            if 'assignments' in entry:
                raw_assignments = _list(entry.get('assignments'))
                settled_assignments = [
                    a for a in raw_assignments
                    if isinstance(a, dict) and a.get('active') is False and isinstance(a.get('accepted_at'), str)
                ]
                if len(settled_assignments) != len(raw_assignments) or not isinstance(entry['assignments'], list):
                    updated['binding_unavailable'] = True
                if settled_assignments:
                    updated['assignments'] = settled_assignments
                else:
                    updated.pop('assignments', None)
            updated.pop('segments', None)
            updated.pop('review_limit', None)
            updated.pop('task_worktree', None)
            entry = updated
        elif observed is not None and row.get('lane') in ('now', 'paused'):
            if (('events' in entry and not isinstance(entry['events'], list))
                    or ('assignments' in entry and not isinstance(entry['assignments'], list))):
                entry = dict(entry, segments_unavailable=True)
            else:
                try:
                    segments = _timeline_segments(entry, observed)
                    if segments:
                        entry = dict(entry, segments=segments)
                except Exception:
                    entry = dict(entry, segments_unavailable=True)
        if has_task_binding:
            entry = dict(entry, task_stage_coverage='today-partial' if not stale and observed is not None else 'unknown')
        history[ident] = entry
    return {'work': history, 'work_unavailable': not isinstance(stored.get('work'), dict),
            'omitted_rows': stored.get('omitted_rows', 0), 'omitted_events': stored.get('omitted_events', 0)}


def _owner_card_question_row(read, record, work, holders, deadline):
    from ce_owner_requests import same_sender
    from ce_shared_fmt import WORK_OPEN as OPEN

    thread, source = record['thread'], status._dict(record.get('source'))
    sender = status._dict(source.get('observed'))
    project, run, place = thread.get('project'), source.get('answer_run'), sender.get('worktreePath')
    if (source.get('kind') != 'orca' or not isinstance(project, str) or not c.REPO.fullmatch(project)
            or not isinstance(run, str) or not re.fullmatch(r'run_[A-Za-z0-9_-]{1,64}', run)
            or not isinstance(place, str) or Path(place).parent != c.WORKTREES / project
            or thread.get('task') != Path(place).name or thread.get('host') != 'local'
            or sender.get('executionHostId') != 'local'
            or not all(isinstance(sender.get(k), str) and sender[k]
                       for k in ('handle', 'incarnationId', 'agentIdentity', 'tabId', 'leafId'))
            or thread.get('terminal') != sender['handle'] or thread.get('incarnation') != sender['incarnationId']):
        return None
    candidates = [task for task in read.owner_card_tasks if task.get('run') == run or task.get('worktree') == place]
    if len(candidates) != 1:
        return None
    task, = candidates
    objective = task.get('objective')
    if (task.get('project') != project or task.get('run') != run or task.get('worktree') != place
            or task.get('terminal') != sender['handle'] or task.get('state') not in OPEN
            or not isinstance(objective, str)
            or not pod_reads.NAME.fullmatch(objective)):
        return None
    issue = re.fullmatch(r'issue-([1-9][0-9]{0,6})', objective)
    number = int(issue[1]) if issue else None
    ident = project + '#' + issue[1] if issue else 'pod:' + project + '/' + objective
    issue_url = f'https://github.com/{c.OWNER}/{project}/issues/{number}' if issue else None
    if any('issue' in binding and (type(binding['issue']) is not int or binding['issue'] != number)
           for binding in (task, thread)):
        return None
    row = work.get(ident)
    if (not row or row['lane'] != 'now' or row['repo'] != project or row.get('run') != run
            or row.get('number') != number or issue_url
            and (row.get('url') != issue_url or task.get('link') not in (None, issue_url))):
        return None
    binding = dict(run=run, worktree=place, terminal=sender['handle'], incarnation=sender['incarnationId'],
                   agent=sender['agentIdentity'])
    key = tuple(binding.values())
    if key not in holders:
        holders[key] = read.holder(binding, deadline)
    current = holders[key]
    if current:
        pane = current[0]
        if (pane['connected'] and same_sender(sender, pane)
                and all(sender[k] == pane.get(k) for k in ('tabId', 'leafId'))):
            return ident
    return None


def _owner_card_operation_row(admin, record, work):
    decision = record['decision']
    if decision.get('capability') != 'admin.resolve':
        return None
    proposer, thread = decision['proposer'], record['thread']
    sender = status._dict(status._dict(record.get('source')).get('observed'))
    if (thread.get('route') != 'standalone' or thread.get('project') != proposer['project']
            or sender.get('executionHostId') != 'local' or sender.get('handle') != proposer['terminal']
            or sender.get('worktreePath') != proposer['worktree']):
        return None
    args = decision['args']
    ident = args.get('op')
    if not isinstance(ident, str) or not st.OP_ID.fullmatch(ident):
        return None
    row = work.get(ident)
    if row and row.get('work_state') == 'unknown' and row.get('title') == decision['binding']['capability']:
        preview, sealed = admin.card_settlement(args)
        if sealed == decision['binding'] and preview['op']['id'] == ident and preview['op']['state'] == 'unknown':
            return ident
    return None


def _view_owner_cards(read, work, *, now, stale, for_digest=False, verify_bindings=True,
                      on_cleanup_unknown=None):
    from ce_admin import Refusal as AdminRefusal
    from ce_hermes_broker import ReadCleanupUnknown, Refusal as ObserveRefusal
    from ce_owner_requests import IDENT, ordinary_reply_card, workboard_card_id

    cards, coverage = read.live_owner_cards(now)
    if not cards and coverage == 'complete':
        return None
    by_id = {}
    for row in work:
        by_id[row['id']] = None if row['id'] in by_id else row
    deadline = time.monotonic() + OWNER_CARD_BINDING_SECONDS
    holders, display = {}, []
    if for_digest:
        selected = cards
    else:
        identities = Counter(ident for _, record in cards
                             if isinstance(ident := record.get('id'), str) and IDENT.fullmatch(ident))
        ready = [entry for entry in cards if not entry[0].get('not_delivered')]
        failed = [entry for entry in cards if entry[0].get('not_delivered')]
        selected = ready[:OWNER_CARD_LIMIT] + failed[:OWNER_CARD_LIMIT]
    for card, record in selected:
        if for_digest and not card.get('not_delivered'):
            card = dict(card, title=status._owner_card_title(record, status._dict(record.get('decision')), full=True))
        elif (not card.get('not_delivered') and ordinary_reply_card(record) and not record.get('decision_origin')
              and status._dict(record.get('source')).get('kind') == 'orca'):
            card['card_proof'] = status._owner_card_proof(record)
        if not for_digest and not card.get('not_delivered'):
            ident = record.get('id')
            if isinstance(ident, str) and identities[ident] == 1:
                # Card links survive binding and delivery-proof changes.
                card['card_id'] = workboard_card_id(ident)
        if verify_bindings and not stale and not getattr(read, '_native_halted', False) and time.monotonic() < deadline:
            try:
                card['work_id'] = (_owner_card_question_row(read, record, by_id, holders, deadline)
                                   if card['kind'] == 'question' else _owner_card_operation_row(read.admin, record, by_id))
                if (card['work_id'] and not card.get('not_delivered')
                        and record.get('options') == ['Ship with a known limit', 'Split', 'One more round', 'Park']):
                    card['review_limit'] = True
            except ReadCleanupUnknown as error:
                if on_cleanup_unknown is not None:
                    on_cleanup_unknown(error)
                elif hasattr(read, '_mark_cleanup_unknown'):
                    read._mark_cleanup_unknown(error)
                else:
                    read._native_halted = True
            except (OSError, KeyError, TypeError, ValueError, TimeoutError, st.StoreError, AdminRefusal, ObserveRefusal):
                pass  # The card was read; the work binding could not be verified.
            if getattr(read, '_native_halted', False) and on_cleanup_unknown is not None:
                on_cleanup_unknown(None)
        display.append(card)
    return {'cards': display, 'coverage': coverage, 'omitted_cards': len(cards) - len(display)}


_KPI_SPARK_DAYS = 7
_KPI_SPARK_METRICS = ('needs_you', 'moving', 'needs_look')
_KPI_SPARK_MAX = 1_000_000


def _kpi_window_days(now):
    if not status._dated(now):
        return []
    today = dt.datetime.fromtimestamp(now, CHINA).date()
    return [(today - dt.timedelta(days=offset)).isoformat() for offset in range(_KPI_SPARK_DAYS - 1, -1, -1)]


def _kpi_daily_sample(work, *, requests=None, work_complete=False, requests_complete=False):
    """Compute today's verified Dashboard KPI counts (needs_you, moving, needs_look) without fabricating unread sources."""
    sample = {}
    if work_complete and isinstance(work, list):
        paused_ids = set()
        for row in work:
            if not isinstance(row, dict):
                continue
            ident = row.get('id')
            st_val = row.get('state')
            if not ident or st_val in ('notice', 'rejected', 'unknown'):
                continue
            lane = row.get('lane')
            is_held = (lane == 'now' and (st_val == 'paused' or bool(row.get('parked')))) or (
                row.get('pod_hold') is True and lane in ('now', 'paused')
            )
            if is_held:
                paused_ids.add(ident)
        moving = 0
        look_active = 0
        for row in work:
            if not isinstance(row, dict):
                continue
            ident = row.get('id')
            st_val = row.get('state')
            if (row.get('lane') != 'now' or row.get('parked') or ident in paused_ids
                    or st_val in ('notice', 'rejected', 'unknown')):
                continue
            if st_val == 'working':
                moving += 1
            elif st_val in ('blocked', 'failed', 'silent'):
                look_active += 1
        sample['moving'] = min(_KPI_SPARK_MAX, moving)
        sample['needs_look'] = min(_KPI_SPARK_MAX, look_active + len(paused_ids))
    if work_complete and isinstance(work, list) and requests_complete and isinstance(requests, list):
        open_requests = sum(1 for req in requests if isinstance(req, dict) and req.get('state') == 'open')
        you_rows = sum(1 for row in work if isinstance(row, dict) and row.get('lane') == 'you' and not row.get('parked'))
        sample['needs_you'] = min(_KPI_SPARK_MAX, open_requests + you_rows)
    return sample


def _update_kpi_daily(previous, sample, *, now):
    """Carry forward up to 7 China days of validated daily KPI observations and record today's observed metrics."""
    days = _kpi_window_days(now)
    if not days:
        return {}
    allowed = set(days)
    daily = {}
    raw_prev = status._dict(status._dict(previous).get('kpi_daily'))
    for day in days:
        entry = raw_prev.get(day)
        if not isinstance(entry, dict):
            continue
        cleaned = {
            key: entry[key]
            for key in _KPI_SPARK_METRICS
            if type(entry.get(key)) is int and 0 <= entry[key] <= _KPI_SPARK_MAX
        }
        if cleaned:
            daily[day] = cleaned
    today = days[-1]
    if isinstance(sample, dict) and today in allowed:
        today_entry = dict(daily.get(today) or {})
        for key in _KPI_SPARK_METRICS:
            val = sample.get(key)
            if type(val) is int and 0 <= val <= _KPI_SPARK_MAX:
                today_entry[key] = val
        if today_entry:
            daily[today] = today_entry
    return daily


def _kpi_sparks(kpi_daily, *, now, stale):
    """Build validated `kpi_sparks` series (2..7 real China days per metric; never pads missing days)."""
    if stale or not status._dated(now) or not isinstance(kpi_daily, dict):
        return None
    days = _kpi_window_days(now)
    if not days:
        return None
    out = {}
    for metric in _KPI_SPARK_METRICS:
        series = []
        for day in days:
            entry = kpi_daily.get(day)
            if isinstance(entry, dict) and type(entry.get(metric)) is int and 0 <= entry[metric] <= _KPI_SPARK_MAX:
                series.append(entry[metric])
        if len(series) >= 2:
            out[metric] = series
    return out or None


_STAGE_MEDIAN_WINDOW_S = 7 * 86400
_STAGE_MEDIAN_MAX_MINS = 525_600
_STAGE_MEDIAN_STATE_MAP = {
    'queued': 'queued',
    'recorded': 'queued',
    'sending': 'queued',
    'requested': 'queued',
    'planned': 'queued',
    'cancel-requested': 'queued',
    'working': 'working',
    'running': 'working',
    'starting': 'working',
    'in-review': 'in review',
    'delivered': 'delivered',
    'cleaned': 'delivered',
    'done': 'delivered',
}


def _stage_medians_7d(timeline, *, now, stale):
    """Compute validated 7-day median minutes per Flow stage from verified timeline segments and Pod merges."""
    if stale or not status._dated(now):
        return None
    work_history = status._dict(status._dict(timeline).get('work'))
    if not work_history:
        return None
    window_start = float(now) - _STAGE_MEDIAN_WINDOW_S
    samples = {'queued': [], 'working': [], 'in review': [], 'delivered': []}
    for entry in work_history.values():
        if not isinstance(entry, dict):
            continue
        totals = {'queued': 0.0, 'working': 0.0, 'in review': 0.0, 'delivered': 0.0}
        try:
            segs = _timeline_segments(entry, now, window_start=window_start)
        except Exception:
            segs = []
        for seg in segs:
            stage = _STAGE_MEDIAN_STATE_MAP.get(seg.get('state'))
            if stage is None:
                continue
            s_at = _seconds(seg.get('start_at'))
            e_at = _seconds(seg.get('end_at'))
            if s_at is not None and e_at is not None and e_at > s_at:
                totals[stage] += e_at - s_at
        # Verified Pod merge to close (or observation if still open).
        if totals['delivered'] == 0.0:
            raw_events = _list(entry.get('events'))
            merged_times = []
            closed_times = []
            for ev in raw_events:
                if not isinstance(ev, dict):
                    continue
                at = _seconds(ev.get('at'))
                if at is None or not _bounded_dated(at, upper=now):
                    continue
                if ev.get('source') == 'pod' and ev.get('kind') == 'merged':
                    merged_times.append(at)
                elif ev.get('source') in ('github', 'step') and ev.get('kind') in ('closed', 'done', 'dropped'):
                    closed_times.append(at)
            if merged_times:
                first_merge = min(merged_times)
                after_close = min((t for t in closed_times if t >= first_merge), default=None)
                span_end = after_close if after_close is not None else float(now)
                span_start = max(window_start, first_merge)
                if span_end > span_start and span_end <= now:
                    totals['delivered'] += span_end - span_start
        for stage, seconds in totals.items():
            if seconds > 0.0:
                samples[stage].append(seconds / 60.0)
    out = {}
    for stage in ('queued', 'working', 'in review', 'delivered'):
        vals = samples[stage]
        if not vals:
            continue
        mins = int(round(statistics.median(vals)))
        if 1 <= mins <= _STAGE_MEDIAN_MAX_MINS:
            out[stage] = mins
    return out or None


_SINCE_EVENTS_LIMIT = 200
_CARD_ID_HEX = re.compile(r'[a-f0-9]{64}\Z')


def _since_events(found, needs, opened_steps, *, now, stale):
    """Build one validated Workboard field with event timestamps for the Dashboard since-you-last-looked strip."""
    if stale or not status._dated(now):
        return None
    shipped = []
    seen_releases = set()
    for index, row in enumerate(_list(found.get('release_rows'))):
        if not isinstance(row, dict):
            continue
        stamp = status._record_time(row.get('at'))
        if stamp is None:
            continue
        ts = stamp.timestamp()
        if not status._dated(ts) or ts > now:
            continue
        rid = row.get('id')
        key = rid if isinstance(rid, str) and rid else (row.get('product'), row.get('version'), int(ts), index)
        if key in seen_releases:
            continue
        seen_releases.add(key)
        shipped.append(int(ts))
    shipped.sort(reverse=True)
    del shipped[_SINCE_EVENTS_LIMIT:]

    reviews = []
    seen_reviews = set()
    timeline_work = status._dict(found.get('timeline')).get('work')
    if isinstance(timeline_work, dict):
        for work_id, entry in timeline_work.items():
            if not isinstance(entry, dict):
                continue
            for index, rec in enumerate(_list(entry.get('assignments'))):
                if not isinstance(rec, dict):
                    continue
                if rec.get('role') != 'review' or rec.get('verdict') != 'fail':
                    continue
                stamp = status._record_time(rec.get('verdict_at'))
                if stamp is None:
                    continue
                ts = stamp.timestamp()
                if not status._dated(ts) or ts > now:
                    continue
                aid = rec.get('assignment')
                key = (work_id, aid if isinstance(aid, str) and aid else index)
                if key in seen_reviews:
                    continue
                seen_reviews.add(key)
                reviews.append(int(ts))
    reviews.sort(reverse=True)
    del reviews[_SINCE_EVENTS_LIMIT:]

    questions = []
    if (isinstance(needs, dict) and needs.get('coverage') in ('complete', 'partial')
            and isinstance(needs.get('cards'), list)):
        raw_cards = needs['cards']
        card_id_counts = Counter(
            cid for card in raw_cards
            if isinstance(card, dict) and isinstance(cid := card.get('card_id'), str) and _CARD_ID_HEX.fullmatch(cid)
        )
        for card in raw_cards:
            if not isinstance(card, dict) or card.get('not_delivered') is True:
                continue
            opened_at = card.get('opened_at')
            if type(opened_at) not in (int, float) or not status._dated(opened_at) or opened_at > now:
                continue
            expires_at = card.get('expires_at')
            if expires_at is not None:
                if type(expires_at) not in (int, float) or not status._dated(expires_at) or expires_at <= opened_at:
                    continue
                if expires_at <= now:
                    continue
            cid = card.get('card_id')
            href = (f'/steps#step-card-{cid}'
                    if isinstance(cid, str) and _CARD_ID_HEX.fullmatch(cid) and card_id_counts[cid] == 1
                    else '/steps')
            questions.append({'at': int(opened_at), 'href': href})

    for step in _list(opened_steps):
        if not isinstance(step, dict) or step.get('status') != 'open':
            continue
        if isinstance(step.get('blocker'), str) and step['blocker'].strip():
            continue
        sid = step.get('id')
        if not isinstance(sid, str) or not STEP_ID.fullmatch(sid):
            continue
        stamp = status._record_time(step.get('created'))
        if stamp is None:
            continue
        ts = stamp.timestamp()
        if not status._dated(ts) or ts > now:
            continue
        questions.append({'at': int(ts), 'href': f'/steps/{sid}'})

    questions.sort(key=lambda item: item['at'], reverse=True)
    del questions[_SINCE_EVENTS_LIMIT:]
    if not (shipped or reviews or questions):
        return None
    return {'shipped': shipped, 'reviews': reviews, 'questions': questions}


def _view_plan_so_far_posts(admin, *, now, stale):
    """Project validated Plan so far post rows from telegram-results for Needs-you (never parses post bodies)."""
    if stale or not status._dated(now):
        return []
    store = getattr(admin, 'store', None)
    root = getattr(store, 'root', None)
    if root is None:
        return []
    from ce_telegram_results import ResultStore
    try:
        rows = ResultStore(Path(root) / 'telegram-results').plan_so_far_posts(now=now)
    except Exception:
        return []
    # Each link opens the current file, so project only the newest post for that path.
    posts = {}
    for row in rows:
        path = row['evidence_path']
        if path in posts:
            continue
        posts[path] = {
            'revision': row['id'],
            'plan': row['analyst'],
            'title': row['tldr'],
            'age': status.short_time(row['recorded_at'], now),
            'href': '/files/evidence/' + path,
        }
    return list(posts.values())


def view(admin, *, now, part='board', initial=False, tab_observation=False, native_halted=False, halt_state=None,
         last_follow_up_threads=()):
    found, at = _cached(admin)
    read = status.Sources(admin, page=part == 'page')

    def is_halted():
        return bool(native_halted or (halt_state and halt_state.get('halted')) or getattr(read, '_native_halted', False))

    def record_halt(error=None):
        unit = getattr(error, 'unit', None) if error is not None else None
        if unit is None:
            unit = getattr(read, '_native_halt_unit', None)
        if hasattr(read, '_mark_cleanup_unknown_unit'):
            read._mark_cleanup_unknown_unit(unit)
        else:
            read._native_halted = True
        if halt_state is not None:
            halt_state['halted'] = True
            resolved = getattr(read, '_native_halt_unit', None) or status._observe_unit(unit)
            if resolved and not halt_state.get('unit'):
                halt_state['unit'] = resolved

    if is_halted():
        record_halt(None)
    base = [line(g, 200) for g in _list(found.get('gaps')) if g != RECOVERY_GAP][:32]
    recovery, detail = _recovery_row(read, base)
    cached_work = _list(found.get('work'))
    # Old snapshots lack the operation kind and used the mutable updated_at as the close time.
    excluded = {'orca-recovery'} | {
        row['id'] for row in cached_work if _closed_operation(row)
        and (row.get('kind') != 'operation' or not _recent_settlement(now, _seconds(row.get('closed_at'))))
    }
    if part == 'details':
        details = [row for row in _list(found.get('details')) if row.get('id') not in excluded]
        if recovery:
            details.append({'id': recovery['id'], 'record': line(detail, 300)})
        return _fit({'details': details}, ('details',), lambda cut: None)
    steps = Board(admin.store, clock=lambda: now).read(wait=part != 'page')['steps']
    opened = [dict(s, source='step') for s in sorted(
        (s for s in steps if s['status'] == 'open'), key=lambda s: _step_timestamp(s['created']))]
    settled = [dict(s, source='step') for s in sorted(
        (s for s in steps if s['status'] != 'open'
         and now - _step_timestamp(s['closed']).timestamp() <= KEEP_SECONDS),
        key=lambda s: _step_timestamp(s['closed']), reverse=True)]
    work = [row for row in cached_work if row.get('id') not in excluded]
    if recovery:
        work.append(recovery)
    work.extend(_stale_wait_rows(read, now))
    work.extend(_late_ci_wake_rows(read, now))
    if empty_row := _empty_queue_row(read, now):
        work.append(empty_row)
    work.extend(_owed_follow_up_rows(admin, now, base, last_follow_up_threads))
    agents = _list(found.get('agents'))
    if part == 'board':
        # The diagnostic build projects this reply. Give it the verified display title without the private marker.
        agents = list(agents)
        for index, row in enumerate(agents):
            if isinstance(row, dict) and '_direct_coordinator' in row:
                agent = dict(row)
                if agent.pop('_direct_coordinator') is True:
                    agent['direct_task_title'] = _text(agent.get('agent_title'))
                agents[index] = agent
    releases = [row for row in _list(found.get('releases')) if isinstance(row, dict)
                and (row.get('id'), row.get('product')) in (('dev', 'OS'), ('edge', 'ce-edge'))]
    out = {'work': work, 'releases': releases, 'agents': agents, 'settled': settled}
    if at is None:
        base.append('Records: no generated board yet. The OM timer refreshes it about every four minutes while monitoring is active.')
    if not initial and not is_halted():
        overlay_extra = {'on_cleanup_unknown': record_halt} if halt_state is not None else {}
        _pending_pod_runs(work, base, read, now, page=part == 'page', **overlay_extra)
        if getattr(read, '_native_halted', False) and halt_state is not None:
            record_halt(None)
    elif is_halted() and not initial and any(row.get('lane') == 'paused' for row in work):
        overlay_gap = 'Pod: pending Run overlay skipped after native-read halt'
        if overlay_gap not in base:
            base.append(overlay_gap)
    work.sort(key=_order)
    build = {'id': 'build', 'schema': SCHEMA, 'at': _iso(now), 'records_at': _iso(at) if at is not None else '',
             'stale': at is None or not 0 <= now - at <= status.MAX_AGE, 'work_rows': len(work),
             'steps_open': len(opened), 'agents': len(out['agents']),
             'incomplete': _list(found.get('incomplete')) if at is not None else ['board'], 'gaps': list(base)}
    for field in ('pod_inventory_observed', 'pod_hold_reports_observed'):
        if type(found.get(field)) is bool:
            build[field] = found[field]
    today = dt.datetime.fromtimestamp(now, CHINA).date().isoformat()
    closed = status._dict(found.get('closed_7d'))
    folded = _list(found.get('folded'))
    if folded:
        build.update(folded_operations=folded, folded_count=len(folded))
    roles = _view_role_evidence(found.get('role_evidence'), now, stale=build['stale'])
    if 'role_evidence' in found:
        build['role_evidence'] = roles
    if part == 'board':
        out['agents'] = _filter_board_agent_timing(out['agents'], build)
    if part == 'page' and not build['stale'] and roles:
        try:
            work = _view_holder_routes(work, roles)
            out['work'] = work
        except Exception as error:
            gap = 'Holder routes unavailable: ' + type(error).__name__
            base.append(gap)
            build['gaps'].append(gap)
    out.update(steps=opened, build=[build])

    def note(cut):
        build['gaps'] = base + ['Board: ' + str(n) + ' ' + ('done or dropped steps' if name == 'settled' else name)
                                + ' omitted to fit the reply' for name, n in cut.items() if n]
    # The least current rows go first, then done or dropped steps; j3w1's open steps are never cut (their cap and the
    # 8 KiB bound keep them inside one reply).
    _fit(out, ('role evidence rows', 'folded role operations', 'work', 'agents', 'settled'), note,
         nested={'role evidence rows': roles, 'folded role operations': folded})
    out['steps'] = opened + out.pop('settled')
    if part == 'page':
        if tab_observation:
            build['snapshot_at'] = at
        release_titles = _release_issue_titles(cached_work)
        build['release_history'] = _release_history(
            found.get('release_history'), stale=build['stale'], issue_titles=release_titles,
        )
        build['shipped_14d'] = _release_install_series(found, today, stale=build['stale'])
        observed = at if at is not None and dt.datetime.fromtimestamp(at, CHINA).date().isoformat() == today else None
        build['timeline'] = _view_timeline(found.get('timeline'), work, stale=build['stale'], observed=observed)
        if isinstance(found.get('release_rows'), list):
            build['release_rows'] = _release_catalog_rows(
                found['release_rows'], stale=build['stale'], issue_titles=release_titles,
            )
        if isinstance(found.get('release_catalog_gap'), str):
            build['gaps'].append(line(found['release_catalog_gap'], 200))
        if not build['stale'] and isinstance(found.get('usage'), dict):
            build['usage'] = found['usage']
        live_wait_warnings = None if build['stale'] else _read_pod_wait_warnings(read, now)
        waits_view = _view_pod_waits(found.get('pod_waits'), stale=build['stale'],
                                     live_owner_warnings=live_wait_warnings,
                                     drop_unverified_warnings=True)
        if waits_view['status'] == 'ok':
            owner_idents = [item['value'] for item in waits_view['items'] if item['type'] == 'owner']
            if owner_idents:
                try:
                    owner_rows = read.owner_wait_requests(owner_idents)
                except Exception:
                    owner_rows = None
                waits_view = _view_pod_waits(
                    found.get('pod_waits'), stale=build['stale'],
                    owner_requests=owner_rows,
                    live_owner_warnings=live_wait_warnings,
                    drop_unverified_warnings=True,
                )
            if waits_view['status'] == 'ok':
                build['pod_waits'] = waits_view
        # Pod's paused and soft-drained pools (the header and the Agent Map's pool chips) on every page read
        for key in ('paused_agents', 'soft_drained_agents'):
            if isinstance(found.get(key), list):
                build[key] = [line(name, 40) for name in found[key] if isinstance(name, str)][:16]
        try:
            cards_extra = {'on_cleanup_unknown': record_halt} if halt_state is not None else {}
            needs = _view_owner_cards(
                read, work, now=now, stale=build['stale'],
                verify_bindings=not initial and not is_halted(),
                **cards_extra,
            )
            if getattr(read, '_native_halted', False) and halt_state is not None:
                record_halt(None)
            if needs is not None and (not isinstance(needs, dict) or not isinstance(needs.get('cards'), list)
                    or needs.get('coverage') not in ('complete', 'partial', 'unavailable')
                    or type(needs.get('omitted_cards')) is not int or needs['omitted_cards'] < 0):
                raise ValueError('Malformed owner card projection')
        except Exception:
            needs = {'cards': [], 'coverage': 'unavailable', 'omitted_cards': 0}
        if needs is None:
            needs = {'cards': [], 'coverage': 'complete', 'omitted_cards': 0}
        build['needs_you'] = needs
        if tab_observation:
            plan_posts = _view_plan_so_far_posts(admin, now=now, stale=build['stale'])
            if plan_posts:
                needs = dict(needs, posts=plan_posts)
                build['needs_you'] = needs
            kpi_sparks = _kpi_sparks(found.get('kpi_daily'), now=now, stale=build['stale'])
            if kpi_sparks is not None:
                build['kpi_sparks'] = kpi_sparks
            stage_medians = _stage_medians_7d(found.get('timeline'), now=now, stale=build['stale'])
            if stage_medians is not None:
                build['stage_medians_7d'] = stage_medians
            since_events = _since_events(found, needs, opened, now=now, stale=build['stale'])
            if since_events is not None:
                build['since_events'] = since_events
        if initial:
            build['snapshot_first'] = True
        if needs['cards'] and not build['stale']:
            from ce_telegram_relay import current_public_bot

            if (public_bot := current_public_bot(found.get('public_bot'), now)) is not None:
                needs['telegram_url'] = 'https://t.me/' + public_bot['username']
                build['telegram_until'] = public_bot['fresh_until']
        if gap := OWNER_CARD_GAPS.get(needs['coverage']):
            build['gaps'].append(gap)
    # Optional summary facts cannot displace work rows from the base view.
    observations = {'weekly_delivery': _weekly_delivery_view(read, now)}
    if not build['stale'] and closed.get('through') == today:
        observations['closed_7d'] = closed
    if status._record_time(found.get('github_at')):
        observations['github_at'] = found['github_at']
    if part == 'page' and isinstance(found.get('digest'), dict):
        digest = {}
        for name in ('last_sent_at', 'next_at'):
            value = found['digest'].get(name)
            stamp = status._record_time(value)
            if stamp and (stamp.timestamp() <= now if name == 'last_sent_at' else not build['stale'] and stamp.timestamp() > now):
                digest[name] = value
        observations['digest'] = digest
    for name, value in observations.items():
        build[name] = value
        if part != 'page' and _wire(out) > REPLY_BYTES:
            del build[name]
    return out


def _snapshot_revision(admin):
    try:
        info = (admin.store.root.parent / 'monitor' / 'om-status.json').lstat()
    except OSError:
        return None
    return info.st_dev, info.st_ino, info.st_ctime_ns


def first_work_view(admin, now):
    """The first screen reads only the existing observation, with no live overlays or private card fields."""
    found, at = _cached(admin)
    if at is None or not isinstance(found.get('work'), list):
        return None
    rows = [row for row in _list(found.get('work')) if isinstance(row, dict)
            and row.get('lane') in ('you', 'now', 'paused') and _text(row.get('title'))]
    rows.sort(key=_order)
    stale = not 0 <= now - at <= status.MAX_AGE
    incomplete = _list(found.get('incomplete'))
    now_rows = [row for row in _page_work(rows, {'stale': stale, 'incomplete': incomplete})
                if row['stage'] in ('working', 'paused', 'idle', 'you') and row.get('disposition') != 'superseded']
    return {'seen': status.short_time(at, now), 'stale': stale, 'incomplete': bool(incomplete or found.get('gaps')),
            'total': len(now_rows),
            'rows': [{'title': line(row['item'], 100), 'status': line(row['status'], 24)}
                     for row in now_rows[:5]]}


def _page_read(admin, clock, *, initial, tab_observation=False, native_halted=False, halt_state=None, headroom=0,
               last_follow_up_threads=()):
    def snapshot(now, *, initial):
        extra = {}
        if native_halted or (halt_state and halt_state.get('halted')):
            extra['native_halted'] = True
        if halt_state is not None:
            extra['halt_state'] = halt_state
        if last_follow_up_threads:
            extra['last_follow_up_threads'] = last_follow_up_threads
        current = view(admin, now=now, part='page', initial=initial, tab_observation=tab_observation, **extra)
        return page_reply(current, headroom=headroom)

    revision = _snapshot_revision(admin)
    page = snapshot(clock(), initial=initial)
    build, = page['build']
    now = clock()
    stamp = _seconds(build['records_at'])
    stale = stamp is None or not 0 <= now - stamp <= status.MAX_AGE
    if revision != _snapshot_revision(admin) or stale != build['stale']:
        page = snapshot(now, initial=True)
        build, = page['build']
    if build.get('telegram_until', math.inf) <= clock():
        build.pop('telegram_until')
        build['needs_you'].pop('telegram_url', None)
    return page


PAGE_TABS = frozenset(('agents', 'usage'))


def now_page(page, now):
    """Keep the display facts used by Work → Now and the counts for its navigation."""
    build, = page['build']
    build = dict(build)
    today = now - (now + 8 * 3600) % 86400
    day = dt.datetime.fromtimestamp(now, CHINA).date().isoformat()
    week = today - 6 * 86400
    counts = dict(open=0, next=0, done=0, closedToday=0, closed7=0, dated=False)
    projects = {}
    work = []
    for row in page['work']:
        if re.match(r'^(page-)?gap:', row['id']):
            continue
        stage = 'done' if row.get('disposition') == 'superseded' else row['stage']
        if stage in ('working', 'idle', 'paused', 'you'):
            work.append(row)
            continue
        bucket = 'open' if stage == 'backlog' else stage
        if bucket not in ('open', 'next', 'done'):
            continue
        counts[bucket] += 1
        repo = projects.setdefault(row['repo'], dict(q=0, o=0, d=0)) if row.get('repo') else None
        if bucket == 'done':
            closed = _seconds(row.get('closed_at'))
            counts['dated'] |= closed is not None
            if closed is not None and closed >= week:
                counts['closed7'] += 1
                if repo is not None:
                    repo['d'] += 1
                if closed >= today and row.get('kind') in ('issue', 'pr'):
                    counts['closedToday'] += 1
        elif repo is not None:
            repo['q' if bucket == 'next' else 'o'] += 1
    # Keep only references the existing Now rows, Pod titles or owner cards can use.
    # The renderer still checks the repository and the issue's own URL before offering Open.
    number_pattern = re.compile(r'#([1-9][0-9]*)')
    reference_fields = ('id', 'idle_reason', 'report_reason', 'report_blocker', 'work_blocker', 'blocker',
                        'unblocker', 'next', 'report_next_step')
    numbers = {number for row in work for name in reference_fields
               for number in number_pattern.findall(_text(row.get(name)))}
    numbers.update(match[1] for row in work if (match := re.search(r'/issue-([1-9][0-9]*)(?:-|$)', row['id'])))
    card_targets = {_text(card.get('work_id')) for card in _list(status._dict(build.get('needs_you')).get('cards'))
                    if isinstance(card, dict)}
    for agent in page['agents']:
        numbers.update(number_pattern.findall(_text(agent.get('issue'))))
    fields = ('id', 'repo', 'item', 'url', 'stage', 'status', 'state', 'disposition',
              'idle_reason', 'report_reason', 'report_blocker', 'work_blocker', 'blocker')
    references = [{name: row[name] for name in fields if name in row} for row in page['work']
                  if not (row['stage'] in ('working', 'idle', 'paused', 'you') and row.get('disposition') != 'superseded')
                  and (row['id'] in card_targets or ROW_ID.fullmatch(row['id']) and row['id'].rsplit('#', 1)[1] in numbers)]
    build['now_only'] = {'counts': counts, 'projects': projects, 'references': references, 'day_start': today * 1000}
    for name in ('roles', 'role_evidence', 'kpi_sparks', 'stage_medians_7d', 'since_events'):
        build.pop(name, None)
    if isinstance(build.get('needs_you'), dict) and 'posts' in build['needs_you']:
        build['needs_you'] = {k: v for k, v in build['needs_you'].items() if k != 'posts'}
    # Work's bars and their popups use these same events, including the report's words.
    if isinstance(build.get('timeline'), dict):
        timeline = build['timeline']
        timelines = status._dict(timeline.get('work'))
        build['timeline'] = {k: timeline[k] for k in ('omitted_rows', 'omitted_events') if k in timeline}
        build['timeline']['work'] = {row['id']: timelines[row['id']] for row in work if row['id'] in timelines}
    if isinstance(build.get('release_history'), dict):
        history = dict(build['release_history'])
        history.pop('history', None)
        raw_notes = _list(history.get('notes'))
        detail_note_indices = _dashboard_detail_indices(raw_notes, ce_only=False, limit=5)
        projected_notes = []
        for idx, r in enumerate(raw_notes):
            if not isinstance(r, dict):
                continue
            item = {k: r[k] for k in ('version', 'date', 'publication') if k in r}
            if idx in detail_note_indices:
                for k in ('title', 'issues', 'issue_names'):
                    if k in r:
                        item[k] = r[k]
                if 'summary' in r and (r.get('date') == day or (not r.get('title') and not r.get('issue_names'))):
                    item['summary'] = r['summary']
            elif 'summary' in r and r.get('date') == day:
                item['summary'] = r['summary']
            projected_notes.append(item)
        history['notes'] = projected_notes
        build['release_history'] = history
    if isinstance(build.get('release_rows'), list):
        catalog = build['release_rows']
        # Expiry needs the GitHub marker even for a published release (prerelease=False).
        base_fields = ('product', 'version', 'date', 'publication', 'prerelease', 'dev')
        detail_fields = ('at', 'title', 'issues', 'issue_names')
        detail_row_indices = _dashboard_detail_indices(catalog, ce_only=True, limit=5)
        projected_rows = []
        for idx, row in enumerate(catalog):
            if not isinstance(row, dict):
                continue
            item = {key: row[key] for key in base_fields if key in row}
            if idx in detail_row_indices:
                for key in detail_fields:
                    if key in row:
                        item[key] = row[key]
                if 'summary' in row and not row.get('title') and not row.get('issue_names'):
                    item['summary'] = row['summary']
            projected_rows.append(item)
        build['release_rows'] = projected_rows
    if isinstance(build.get('pod_waits'), dict):
        build['pod_waits'] = dict(build['pod_waits'], items=list(_list(build['pod_waits'].get('items'))))
    if isinstance(build.get('usage'), dict):
        usage = next((p for p in _list(build['usage'].get('providers'))
                      if isinstance(p, dict) and p.get('provider') == 'claude'), None)
        build['usage'] = {'providers': ([{k: usage[k] for k in ('provider', 'used_percent') if k in usage}]
                                       if usage is not None else [])}
    agent_fields = ('node', 'role', 'status', 'kind', 'project', 'title', 'task', 'where', 'model_short', 'model_source',
                    'issue', 'last_output_minutes', 'handle')
    agents = [{k: r[k] for k in agent_fields if k in r} for r in page['agents']]
    steps = [{**{k: r[k] for k in ('id', 'title', 'status', 'from', 'created', 'blocker')},
              'parts': [], 'part_count': len(r['parts'])} for r in page['steps'] if r['status'] == 'open']
    projected = {**page, 'work': work, 'steps': steps, 'agents': agents, 'build': [build]}
    # Extra navigation counts may exceed the wire limit on an already fitted snapshot.
    return projected if _wire(projected) <= REPLY_BYTES else page


_ROSTER_PROTECTED_ROLES = frozenset({'director', 'lead', 'coordinator', 'analyst', 'concierge'})
_ROSTER_INACTIVE_STATES = frozenset({
    'gone', 'absent', 'stopped', 'parked', 'retired', 'unstarted',
    'succeeded', 'failed', 'abandoned', 'completed', 'ended', 'finished',
    'service_stopped', 'circuit_broken',
})
_ROSTER_WORKER_STATES = frozenset({'working', 'resting', 'prompt', 'queued', 'starting', 'stopping'})
_ROSTER_DISPATCH_ID_RE = re.compile(r'ctx_[A-Za-z0-9_-]{1,124}\Z')
_ROSTER_EFFORTS = frozenset({'', 'minimal', 'min', 'low', 'med', 'medium', 'high', 'xhigh', 'max', 'ultra'})
_ROSTER_POD_ROLES = {
    'builder': ('builder', 'Builder'),
    'implementer': ('builder', 'Builder'),
    'implement': ('builder', 'Builder'),
    'fixer': ('builder', 'Builder'),
    'tester': ('builder', 'Builder'),
    'reviewer': ('reviewer', 'Reviewer'),
    'review': ('reviewer', 'Reviewer'),
    'scout': ('scout', 'Scout'),
    'investigate': ('scout', 'Scout'),
    'challenger': ('scout', 'Scout'),
    'designer': ('designer', 'Designer'),
    'worker': ('worker', 'Worker'),
}
_ROSTER_COMPATIBLE_ROLES = {
    'builder': frozenset({'', 'builder', 'implementer', 'implement', 'fixer', 'tester', 'worker', 'helper'}),
    'designer': frozenset({'', 'designer', 'implementer', 'builder', 'worker', 'helper'}),
    'reviewer': frozenset({'', 'reviewer', 'review', 'worker', 'helper'}),
    'scout': frozenset({'', 'scout', 'investigate', 'challenger', 'worker', 'helper'}),
    'worker': frozenset({'', 'worker', 'helper'}),
}


def _roster_row_inactive(row):
    """True when a board seat/worker row carries any stopped, parked, gone, absent, or settled state."""
    if _text(row.get('connected')).lower() == 'no':
        return True
    for key in ('status', 'state', 'tab'):
        if _text(row.get(key)).lower() in _ROSTER_INACTIVE_STATES:
            return True
    return False


def _is_attributed_board_row(row, *, analyst_nodes):
    """True when an existing board row carries independent attribution or route/guard semantics (never drop)."""
    node_id = _text(row.get('node') or row.get('id'))
    role = _text(row.get('role')).lower()
    parent = _text(row.get('parent') or row.get('parent_id'))
    return bool(
        _text(row.get('assigned_role'))
        or _text(row.get('model_source'))
        or 'analyst_worker_status' in row
        or 'analyst_parent' in row
        or (parent and parent in analyst_nodes)
        or any(k in row for k in ('reviewer_exception', 'requested_route', 'effective_route', 'route_skips'))
        or row.get('unparented') is True
        or _text(row.get('dispatch_id'))
        or _text(row.get('route_dispatch_id'))
        or node_id.startswith('role:')
        or role not in ('', 'helper', 'worker')
    )


def _roster_parent_compatible(existing_row, target_parent_node, parent_row, *,
                              is_coordinator_parent, analyst_nodes):
    """True when `existing_row`'s current parent does not conflict with `target_parent_node`."""
    if existing_row.get('unparented') is True:
        return False
    existing_parent = _text(existing_row.get('parent') or existing_row.get('parent_id'))
    if existing_parent and existing_parent in analyst_nodes:
        return False
    if not existing_parent or existing_parent == target_parent_node:
        return True
    if is_coordinator_parent:
        parent_lead = _text(parent_row.get('lead')) or _text(parent_row.get('parent'))
        parent_project = _text(parent_row.get('project'))
        existing_project = _text(existing_row.get('project'))
        if parent_lead and existing_parent == parent_lead:
            return not (parent_project and existing_project and existing_project != parent_project)
    return False


def _merge_pod_worker_tab_rows(existing_agents, roster_doc):
    """Merge validated live Pod workers (and Director standalone scouts) from the resident roster into Agents rows.

    Preserves existing attributed board rows (including rows without `route_dispatch_id`, enriching only missing
    non-conflicting run/parent/dispatch_id on a copy), deduplicates unattributed generic handle rows, excludes native
    dispatches, and fails closed on missing, stale, gone, stopped, settled, partial, or conflicting bindings.
    """
    rows = list(existing_agents)
    if not isinstance(roster_doc, dict) or not isinstance(roster_doc.get('agents'), list):
        return rows
    roster_agents = roster_doc['agents']

    from ce_roles_thin import RUN as _RUN_RE
    from ce_work import projection as _om_proj, wake

    analyst_nodes = set()
    for row in rows:
        if isinstance(row, dict) and _text(row.get('role')).lower() == 'analyst':
            anode = _text(row.get('node') or row.get('id'))
            if anode:
                analyst_nodes.add(anode)

    handle_counts = {}
    coord_run_counts = {}
    coord_candidates = []
    coordinator_runs_by_node = {}
    director_candidates = []
    protected_handles = set()
    existing_by_dispatch = {}
    existing_by_handle = {}
    seen_nodes = set()

    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        node_id = _text(row.get('node') or row.get('id'))
        if node_id:
            seen_nodes.add(node_id)
        role = _text(row.get('role')).lower()
        handle = _text(row.get('handle'))
        parent_ref = _text(row.get('parent') or row.get('parent_id'))
        if handle:
            handle_counts[handle] = handle_counts.get(handle, 0) + 1
            existing_by_handle.setdefault(handle, []).append(idx)
            is_analyst_designer = (
                role == 'designer'
                and (node_id.startswith('orca-folder:')
                     or parent_ref in analyst_nodes
                     or parent_ref.startswith('orca-folder:'))
            )
            if (node_id.startswith('role:')
                    or role in _ROSTER_PROTECTED_ROLES
                    or 'analyst_worker_status' in row
                    or 'analyst_parent' in row
                    or (parent_ref and parent_ref in analyst_nodes)
                    or is_analyst_designer):
                protected_handles.add(handle)
        raw_did = _text(row.get('dispatch_id'))
        raw_rdid = _text(row.get('route_dispatch_id'))
        if raw_did and raw_rdid and raw_did != raw_rdid:
            existing_by_dispatch.setdefault(raw_did, []).extend((idx, idx))
            existing_by_dispatch.setdefault(raw_rdid, []).extend((idx, idx))
        else:
            did = raw_did or raw_rdid
            if did:
                existing_by_dispatch.setdefault(did, []).append(idx)
        if role == 'coordinator':
            run = _text(row.get('run'))
            if node_id:
                coordinator_runs_by_node[node_id] = run if node_id not in coordinator_runs_by_node else ''
            if run and _RUN_RE.fullmatch(run):
                coord_run_counts[run] = coord_run_counts.get(run, 0) + 1
                coord_candidates.append((run, node_id, handle, row))
        elif role == 'director':
            director_candidates.append((node_id, handle, row))

    coordinators_by_run = {}
    for run, node_id, handle, row in coord_candidates:
        if (node_id and handle.startswith('term_')
                and coord_run_counts.get(run) == 1
                and handle_counts.get(handle) == 1
                and not _roster_row_inactive(row)):
            coordinators_by_run[run] = (node_id, handle, row)

    director_binding = None
    if len(director_candidates) == 1:
        d_node, d_handle, d_row = director_candidates[0]
        if (d_node and d_handle.startswith('term_')
                and handle_counts.get(d_handle) == 1
                and not _roster_row_inactive(d_row)):
            director_binding = (d_node, d_handle, d_row)

    roster_proofs = status._dict(roster_doc.get('dispatch_proofs'))
    bounded = []
    dispatches_seen = 0
    roster_id_counts = {}
    roster_dispatch_counts = {}
    roster_handle_counts = {}
    live_roster_dispatches = set()
    for raw_idx, entry in enumerate(roster_agents):
        if not isinstance(entry, dict) or entry.get('kind') == 'service':
            continue
        did = _text(entry.get('dispatch_id'))
        if did:
            dispatches_seen += 1
            if dispatches_seen > wake.ROSTER_MAX:
                break
        bounded.append((raw_idx, entry))
        eid = _text(entry.get('id'))
        ehandle = _text(entry.get('handle'))
        estate = _text(entry.get('state')).lower()
        inactive_entry = estate in _ROSTER_INACTIVE_STATES
        if eid:
            roster_id_counts[eid] = roster_id_counts.get(eid, 0) + 1
        if did:
            roster_dispatch_counts[did] = roster_dispatch_counts.get(did, 0) + 1
            if not inactive_entry:
                live_roster_dispatches.add(did)
        if ehandle and not inactive_entry:
            roster_handle_counts[ehandle] = roster_handle_counts.get(ehandle, 0) + 1

    drop_indices = set()
    replaced_rows = {}
    appended = []
    claimed_dispatches = set()
    claimed_handles = set()
    claimed_existing = set()

    def _try_enrich_existing(eidx, existing, *, dispatch_id, run_id, w_handle, row_role, role_label,
                             target_parent_node, parent_row, is_coordinator_parent,
                             entry=None, entry_proved=False):
        if eidx in claimed_existing or eidx in drop_indices:
            return
        if _roster_row_inactive(existing):
            return
        existing_node = _text(existing.get('node') or existing.get('id'))
        existing_role = _text(existing.get('role')).lower()
        if (existing_node.startswith('role:')
                or existing_role in _ROSTER_PROTECTED_ROLES
                or 'analyst_worker_status' in existing
                or 'analyst_parent' in existing):
            return
        existing_handle = _text(existing.get('handle'))
        if w_handle and existing_handle and w_handle != existing_handle:
            return
        if w_handle and not existing_handle and w_handle in protected_handles:
            return
        if existing_handle and existing_handle in claimed_handles:
            return
        existing_run = _text(existing.get('run'))
        if existing_run and run_id and existing_run != run_id:
            return
        existing_did = _text(existing.get('dispatch_id'))
        existing_rdid = _text(existing.get('route_dispatch_id'))
        supersede_stale = False
        if existing_did and existing_did != dispatch_id:
            return
        if existing_rdid and existing_rdid != dispatch_id:
            existing_status = _text(existing.get('status') or existing.get('state')).lower()
            entry_state = _text(entry.get('state')).lower() if isinstance(entry, dict) else ''
            live_entry_supersedes = bool(
                w_handle and existing_handle and w_handle == existing_handle
                and entry_state in ('working', 'resting', 'prompt')
            )
            if (existing_rdid not in live_roster_dispatches
                    and (entry_proved or live_entry_supersedes
                         or existing_status in ('idle', 'finished', 'done', 'quiet', 'unknown'))):
                supersede_stale = True
            else:
                return
        if is_coordinator_parent:
            parent_project = _text(parent_row.get('project'))
            existing_project = _text(existing.get('project'))
            if parent_project and existing_project and existing_project != parent_project:
                return
        if not _roster_parent_compatible(
            existing, target_parent_node, parent_row,
            is_coordinator_parent=is_coordinator_parent, analyst_nodes=analyst_nodes,
        ):
            return
        if not supersede_stale and existing_role not in _ROSTER_COMPATIBLE_ROLES.get(row_role, ()):
            return
        updated = dict(existing)
        changed = False
        if run_id and not _text(updated.get('run')):
            updated['run'] = run_id
            changed = True
        if not _text(updated.get('dispatch_id')) or supersede_stale:
            updated['dispatch_id'] = dispatch_id
            changed = True
        if supersede_stale:
            for stale_key in (
                'effective_route', 'requested_route', 'route_skips',
                'reviewer_route_reason', 'reviewer_exception',
                'running_seconds', 'status_source', 'status_reason',
                'last_output_minutes', 'state_since',
            ):
                updated.pop(stale_key, None)
            updated['route_dispatch_id'] = dispatch_id
            updated['role'] = row_role
            updated['role_label'] = role_label
            if 'assigned_role' in updated:
                updated['assigned_role'] = row_role
            if isinstance(entry, dict):
                e_state = _text(entry.get('state')).lower()
                if e_state in _ROSTER_WORKER_STATES:
                    updated['status'] = e_state
                    if 'state' in updated:
                        updated['state'] = e_state
                e_label = _text(entry.get('label'))
                if e_label:
                    updated['title'] = e_label
                    updated['agent_title'] = e_label
                    updated['who'] = e_label
                e_agent = ce_agents.normalize(_text(entry.get('agent'))) if _text(entry.get('agent')) else ''
                e_model = _text(entry.get('model'))
                e_effort = _text(entry.get('effort')).lower()
                if e_agent in ce_agents.DISPLAY_AGENTS and e_model:
                    if e_agent == 'antigravity':
                        e_model, e_effort = _om_proj.split_model_effort(e_model, e_effort)
                    if e_effort not in _ROSTER_EFFORTS:
                        e_effort = ''
                    updated['agent'] = e_agent
                    updated['kind'] = e_agent
                    updated['model'] = e_model
                    updated['effort'] = e_effort
                    updated['model_short'] = _om_proj.model_chip(e_model, e_effort, e_agent)
                    updated['pool'] = _text(entry.get('pool')) or _om_proj.pool_of(e_agent, e_model)
                    updated['model_source'] = _text(entry.get('route_source'))
                else:
                    norm_e_agent = e_agent if e_agent in ce_agents.DISPLAY_AGENTS else 'unknown'
                    updated['agent'] = norm_e_agent
                    updated['kind'] = norm_e_agent
                    updated['model'] = ''
                    updated['effort'] = ''
                    updated['model_short'] = ''
                    updated['pool'] = (
                        _om_proj.pool_of(norm_e_agent, '')
                        if norm_e_agent in ce_agents.DISPLAY_AGENTS and norm_e_agent != 'antigravity' else ''
                    )
                    updated['model_source'] = ''
            changed = True
        elif not _text(updated.get('model')) and isinstance(entry, dict):
            existing_agent = ce_agents.normalize(_text(updated.get('agent') or updated.get('kind')))
            e_agent = ce_agents.normalize(_text(entry.get('agent'))) if _text(entry.get('agent')) else ''
            e_model = _text(entry.get('model'))
            e_effort = _text(entry.get('effort')).lower()
            e_source = _text(entry.get('route_source'))
            if e_agent in ce_agents.DISPLAY_AGENTS and e_agent == existing_agent and e_model:
                if e_agent == 'antigravity':
                    e_model, e_effort = _om_proj.split_model_effort(e_model, e_effort)
                if e_effort not in _ROSTER_EFFORTS:
                    e_effort = ''
                e_pool = _text(entry.get('pool')) or _om_proj.pool_of_agent_row(e_agent, e_model, e_source)
                if e_agent != 'antigravity' or e_pool:
                    updated['model'] = e_model
                    updated['effort'] = e_effort
                    updated['model_short'] = _om_proj.model_chip(e_model, e_effort, e_agent)
                    updated['pool'] = e_pool
                    updated['model_source'] = e_source
                    changed = True
        if _text(updated.get('parent')) != target_parent_node:
            updated['parent'] = target_parent_node
            updated['parent_id'] = target_parent_node
            changed = True
        if not supersede_stale and (
                (existing_role in ('', 'worker', 'helper') and row_role in ('builder', 'reviewer', 'scout', 'designer'))
                or (existing_role == 'implementer' and row_role == 'designer')):
            updated['role'] = row_role
            updated['role_label'] = role_label
            changed = True
        if changed:
            replaced_rows[eidx] = updated
        claimed_existing.add(eidx)
        claimed_dispatches.add(dispatch_id)
        if w_handle:
            claimed_handles.add(w_handle)
        if existing_handle:
            claimed_handles.add(existing_handle)

    for raw_idx, entry in bounded:
        parent_id = _text(entry.get('parent_id'))
        if (entry.get('binding_invalid') is True
                or entry.get('native_origin') is True
                or _text(entry.get('dispatch_owner')).lower() == 'native'):
            continue
        dispatch_id = _text(entry.get('dispatch_id'))
        entry_id = _text(entry.get('id'))
        raw_role = _text(entry.get('role')).lower()
        if (not dispatch_id or not _ROSTER_DISPATCH_ID_RE.fullmatch(dispatch_id)
                or not entry_id or entry_id != f'{raw_role}:{dispatch_id}'
                or raw_role not in _ROSTER_POD_ROLES):
            continue
        if (roster_id_counts.get(entry_id) != 1
                or roster_dispatch_counts.get(dispatch_id) != 1
                or dispatch_id in claimed_dispatches):
            continue
        raw_state = _text(entry.get('state')).lower()
        if raw_state not in _ROSTER_WORKER_STATES and raw_state != '':
            continue
        w_handle = _text(entry.get('handle'))
        if w_handle:
            if (not w_handle.startswith('term_')
                    or roster_handle_counts.get(w_handle) != 1
                    or w_handle in claimed_handles):
                continue
        elif raw_state not in ('queued', 'starting'):
            continue

        run_id = _text(entry.get('run_id'))
        parent_handle = _text(entry.get('parent_handle'))
        is_coordinator_parent = False
        target_parent_node = ''
        parent_row = None

        if (run_id and _RUN_RE.fullmatch(run_id)
                and parent_id == f'coordinator:{run_id}'
                and run_id in coordinators_by_run):
            if entry.get('pod_dispatch') is not True:
                continue
            coord_node, coord_handle, coord_row = coordinators_by_run[run_id]
            if parent_handle != coord_handle:
                continue
            is_coordinator_parent = True
            target_parent_node = coord_node
            parent_row = coord_row
        elif (raw_role == 'scout'
              and entry.get('pod_dispatch') is not True
              and director_binding is not None
              and parent_id == 'director'
              and parent_handle == director_binding[1]
              and (not run_id or _RUN_RE.fullmatch(run_id))):
            target_parent_node, _, parent_row = director_binding
        else:
            # Only display an unresolved dispatch when its worker also has a unique live board pane.
            # A disagreement with a resolved coordinator is a conflict, not an unknown parent.
            handle_matches = existing_by_handle.get(w_handle, ())
            if (entry.get('pod_dispatch') is not True or not _RUN_RE.fullmatch(run_id)
                    or run_id in coordinators_by_run or parent_id not in ('', f'coordinator:{run_id}')
                    or raw_state not in _ROSTER_READY_STATES or len(handle_matches) != 1
                    or w_handle in protected_handles):
                continue
            existing_index, = handle_matches
            existing = rows[existing_index]
            existing_role = _text(existing.get('role')).lower()
            parents = {_text(existing.get(key)) for key in ('parent', 'parent_id')} - {''}
            row_role, role_label = _ROSTER_POD_ROLES[raw_role]
            if (existing_index in claimed_existing or _roster_row_inactive(existing)
                    or existing.get('connected') != 'yes'
                    or existing_role not in _ROSTER_COMPATIBLE_ROLES.get(row_role, ())
                    or _text(existing.get('run')) not in ('', run_id)
                    or len(parents) > 1
                    or any(coordinator_runs_by_node.get(parent, run_id) != run_id
                           or (parent.startswith('coordinator:') and parent != f'coordinator:{run_id}')
                           for parent in parents)
                    or any(_text(existing.get(key)) not in ('', dispatch_id)
                           for key in ('dispatch_id', 'route_dispatch_id'))
                    or any(i != existing_index for i in existing_by_dispatch.get(dispatch_id, ()))):
                continue
            updated = dict(existing, role=row_role, role_label=role_label, parent_unknown=True)
            if title := _text(entry.get('label')):
                updated.update(title=title, agent_title=title)
            replaced_rows[existing_index] = updated
            claimed_existing.add(existing_index)
            claimed_dispatches.add(dispatch_id)
            claimed_handles.add(w_handle)
            continue

        row_role, role_label = _ROSTER_POD_ROLES[raw_role]
        entry_proved = bool(
            isinstance(roster_proofs.get(raw_idx) or roster_proofs.get(str(raw_idx)), str)
            and (roster_proofs.get(raw_idx) or roster_proofs.get(str(raw_idx)))
        )

        dispatch_matches = existing_by_dispatch.get(dispatch_id, [])
        if len(dispatch_matches) > 1:
            continue
        if len(dispatch_matches) == 1:
            eidx = dispatch_matches[0]
            if w_handle and any(hidx != eidx for hidx in existing_by_handle.get(w_handle, ())):
                continue
            _try_enrich_existing(
                eidx, rows[eidx],
                dispatch_id=dispatch_id, run_id=run_id, w_handle=w_handle,
                row_role=row_role, role_label=role_label,
                target_parent_node=target_parent_node, parent_row=parent_row,
                is_coordinator_parent=is_coordinator_parent,
                entry=entry, entry_proved=entry_proved,
            )
            continue

        if w_handle:
            if w_handle in protected_handles:
                continue
            handle_matches = existing_by_handle.get(w_handle, [])
            if len(handle_matches) > 1:
                continue
            if len(handle_matches) == 1:
                hidx = handle_matches[0]
                hrow = rows[hidx]
                if _is_attributed_board_row(hrow, analyst_nodes=analyst_nodes):
                    _try_enrich_existing(
                        hidx, hrow,
                        dispatch_id=dispatch_id, run_id=run_id, w_handle=w_handle,
                        row_role=row_role, role_label=role_label,
                        target_parent_node=target_parent_node, parent_row=parent_row,
                        is_coordinator_parent=is_coordinator_parent,
                        entry=entry, entry_proved=entry_proved,
                    )
                    continue
                hrun = _text(hrow.get('run'))
                hproject = _text(hrow.get('project'))
                parent_project_chk = _text(parent_row.get('project')) if is_coordinator_parent else ''
                if (_roster_row_inactive(hrow)
                        or (hrun and run_id and hrun != run_id)
                        or (is_coordinator_parent and parent_project_chk and hproject and hproject != parent_project_chk)
                        or not _roster_parent_compatible(
                            hrow, target_parent_node, parent_row,
                            is_coordinator_parent=is_coordinator_parent, analyst_nodes=analyst_nodes,
                        )):
                    continue
                drop_indices.add(hidx)

        if entry_id in seen_nodes:
            continue

        worker_state = raw_state if raw_state in _ROSTER_WORKER_STATES else 'unknown'
        raw_agent = _text(entry.get('agent'))
        norm_agent = ce_agents.normalize(raw_agent) if raw_agent else ''
        if norm_agent not in ce_agents.DISPLAY_AGENTS:
            norm_agent = ''
        raw_model = _text(entry.get('model'))
        raw_effort = _text(entry.get('effort')).lower()
        if norm_agent == 'antigravity':
            base_model, eff_norm = _om_proj.split_model_effort(raw_model, raw_effort)
        else:
            base_model, eff_norm = raw_model, raw_effort
        if eff_norm not in _ROSTER_EFFORTS:
            eff_norm = ''
        if not norm_agent:
            base_model = ''
            eff_norm = ''
        raw_pool = _text(entry.get('pool'))
        pool_id = (
            raw_pool if (raw_pool and norm_agent and (base_model or norm_agent != 'antigravity'))
            else (_om_proj.pool_of(norm_agent, base_model)
                  if (norm_agent and (base_model or norm_agent != 'antigravity')) else '')
        )
        route_source = _text(entry.get('route_source')) if base_model else ''
        raw_label = _text(entry.get('label'))
        parent_project = _text(parent_row.get('project')) if is_coordinator_parent else ''
        parent_lead = _text(parent_row.get('lead')) if is_coordinator_parent else ''
        parent_issue = _text(parent_row.get('issue')) if is_coordinator_parent else ''
        parent_issue_url = _text(parent_row.get('issue_url')) if is_coordinator_parent else ''
        parent_issue_title = _text(parent_row.get('issue_title')) if is_coordinator_parent else ''
        parent_depth = (
            parent_row.get('depth')
            if isinstance(parent_row.get('depth'), int)
            else (2 if is_coordinator_parent else 0)
        )
        worker_row = {
            'id': entry_id,
            'node': entry_id,
            'role': row_role,
            'role_label': role_label,
            'title': raw_label or entry_id,
            'agent_title': raw_label,
            'who': raw_label or role_label,
            'parent': target_parent_node,
            'parent_id': target_parent_node,
            'lead': parent_lead,
            'project': parent_project,
            'issue': parent_issue,
            'issue_url': parent_issue_url,
            'issue_title': parent_issue_title,
            'kind': norm_agent or 'unknown',
            'agent': norm_agent or 'unknown',
            'model': base_model,
            'effort': eff_norm,
            'pool': pool_id,
            'model_short': _om_proj.model_chip(base_model, eff_norm, norm_agent) if base_model else '',
            'model_source': route_source,
            'state': worker_state,
            'status': worker_state,
            'handle': w_handle,
            'run': run_id,
            'dispatch_id': dispatch_id,
            'source': 'resident roster',
            'depth': parent_depth + 1,
        }
        since = _text(entry.get('since'))
        if since:
            worker_row['since'] = since
        seen_nodes.add(entry_id)
        claimed_dispatches.add(dispatch_id)
        if w_handle:
            claimed_handles.add(w_handle)
        appended.append(worker_row)

    if not drop_indices and not replaced_rows and not appended:
        return rows
    kept = []
    for idx, row in enumerate(rows):
        if idx in drop_indices:
            continue
        kept.append(replaced_rows.get(idx, row))
    kept.extend(appended)
    return kept


AGENTS_LOG_CAP = 6
_AGENTS_LOG_MAX_ENCODED = 4096 - len('/agents/')
_AGENTS_LOG_AGENT_ID_RE = re.compile(r'^[^\x00-\x1f\x7f\\]{1,512}$')
_AGENTS_LOG_CTRL_RE = re.compile(r'[\x00-\x1f\x7f]')
_AGENTS_LOG_DISPATCH_CTX_RE = re.compile(r'^([^:\s]+):(ctx_[^:\s]+)$')
_AGENTS_LOG_DISPATCH_ID_RE = re.compile(r'^ctx_[A-Za-z0-9_-]{1,124}$')
_AGENTS_LOG_COORDINATOR_RUN_RE = re.compile(r'^coordinator:(run_[A-Za-z0-9-]{1,96})$')
_AGENTS_LOG_RUN_ID_RE = re.compile(r'^run_[A-Za-z0-9-]{1,96}$')
_AGENTS_LOG_ROLE_DIR_RE = re.compile(r'^role:[^/]+/director$')
_AGENTS_LOG_ROLE_MAP = {
    'director': 'director',
    'lead': 'lead',
    'coordinator': 'coordinator',
    'analyst': 'analyst',
    'designer': 'designer',
    'scout': 'scout',
    'investigate': 'scout',
    'helper': 'scout',
    'challenger': 'scout',
    'builder': 'builder',
    'implementer': 'builder',
    'implement': 'builder',
    'fixer': 'builder',
    'tester': 'builder',
    'worker': 'builder',
    'agent': 'builder',
    'reviewer': 'reviewer',
    'review': 'reviewer',
    'security': 'reviewer',
}
_AGENTS_LOG_KIND_MAP = {
    'review_pass': 'PASS',
    'review_fail': 'FAIL',
    'dispatch': 'dispatch',
    'command': 'dispatch',
    'owner_reply': 'dispatch',
    'escalation': 'escalation',
    'question': 'question',
    'done': 'worker_done',
    'status': 'status',
}


def _agents_log_valid_id(value) -> str:
    if not isinstance(value, str) or not _AGENTS_LOG_AGENT_ID_RE.fullmatch(value):
        return ''
    if value != value.strip() or value in ('.', '..'):
        return ''
    try:
        value.encode('utf-8')
    except UnicodeEncodeError:
        return ''
    from urllib.parse import quote
    if len(quote(value, safe="-_.!~*'()")) > _AGENTS_LOG_MAX_ENCODED:
        return ''
    return value


def _agents_log_exact_id(*fields) -> str | None:
    ids = [v for v in fields if v is not None and v != '']
    if not ids:
        return ''
    first = ids[0]
    if all(v == first and _agents_log_valid_id(v) for v in ids):
        return first
    return None


def _agents_log_dispatch_evidence(ident: str, *fields) -> str | None:
    m = _AGENTS_LOG_DISPATCH_CTX_RE.fullmatch(ident) if ident else None
    ids = [v for v in (m.group(2) if m else None, *fields) if v is not None and v != '']
    if not ids:
        return ''
    first = ids[0]
    if any(not isinstance(v, str) or not _AGENTS_LOG_DISPATCH_ID_RE.fullmatch(v) or v != first for v in ids):
        return None
    return first


def _agents_log_known_role(role) -> str:
    return _AGENTS_LOG_ROLE_MAP[role] if isinstance(role, str) and role != 'worker' and role in _AGENTS_LOG_ROLE_MAP else ''


def _agents_log_row_proof(row: dict, raw_node: str | None = None) -> tuple[bool, bool, bool, bool, str, str]:
    """Classify a Board/Agents row's dispatch attribution proof for Log projection and readback.

    Returns `(is_resident, resident_unproved, dispatch_invalid, roster_enriched_only, dispatch_str, all_dispatch_str)`:
    - `roster_enriched_only` is True for non-resident Board rows carrying `dispatch_id` without independent
      dispatch proof from `raw_node` (typed `<role>:<ctx_...>`) or `route_dispatch_id`, or with invalid/conflicting
      dispatch fields.
    - `resident_unproved` is True for direct resident rows (`source == 'resident roster'`) whose state/status
      is `'unknown'` (e.g. after companion loss).
    """
    if raw_node is None:
        raw_node = _agents_log_exact_id(row.get('node'), row.get('id')) or ''
    is_resident = _text(row.get('source')).strip() == 'resident roster'
    status_vals = (
        _text(row.get('st')).strip().lower(),
        _text(row.get('status')).strip().lower(),
        _text(row.get('state')).strip().lower(),
    )
    resident_unproved = is_resident and 'unknown' in status_vals
    all_dispatch = _agents_log_dispatch_evidence(raw_node, row.get('dispatch_id'), row.get('route_dispatch_id'))
    dispatch_invalid = all_dispatch is None
    all_dispatch_str = all_dispatch or ''
    independent_dispatch = _agents_log_dispatch_evidence(raw_node, row.get('route_dispatch_id'))
    roster_enriched_only = row.get('parent_unknown') is True or (
        not is_resident and (dispatch_invalid or (bool(all_dispatch_str) and not independent_dispatch))
    )
    if dispatch_invalid or resident_unproved or roster_enriched_only:
        dispatch_str = ''
    elif is_resident:
        dispatch_str = all_dispatch_str
    else:
        dispatch_str = independent_dispatch or ''
    return is_resident, resident_unproved, dispatch_invalid, roster_enriched_only, dispatch_str, all_dispatch_str


def _agents_log_prune_unproved(agents, orig_log) -> list:
    """Drop cached Agents Log rows whose endpoint lacks current independent or resident proof."""
    if not isinstance(orig_log, list) or not orig_log:
        return list(orig_log) if isinstance(orig_log, list) else []
    suppressed_ids: set[str] = set()
    suppressed_dispatches: set[str] = set()
    if isinstance(agents, list):
        for row in agents:
            if not isinstance(row, dict):
                continue
            _, resident_unproved, dispatch_invalid, roster_enriched_only, _, all_dispatch_str = _agents_log_row_proof(row)
            if not (resident_unproved or dispatch_invalid or roster_enriched_only):
                continue
            for key in ('node', 'id'):
                val = row.get(key)
                if isinstance(val, str) and val:
                    suppressed_ids.add(val)
            if all_dispatch_str:
                suppressed_dispatches.add(all_dispatch_str)
            raw_disp = row.get('dispatch_id')
            if isinstance(raw_disp, str) and _AGENTS_LOG_DISPATCH_ID_RE.fullmatch(raw_disp):
                suppressed_dispatches.add(raw_disp)
    if not suppressed_ids and not suppressed_dispatches:
        return orig_log
    kept = []
    for entry in orig_log:
        if isinstance(entry, list) and len(entry) >= 2 and isinstance(entry[1], str):
            who = entry[1]
            if who in suppressed_ids:
                continue
            m = _AGENTS_LOG_DISPATCH_CTX_RE.fullmatch(who)
            if m and m.group(2) in suppressed_dispatches:
                continue
        kept.append(entry)
    return kept


def _agents_log_rows(agents, events, *, now=None) -> list[list]:
    """Project up to AGENTS_LOG_CAP validated, newest-first display rows from retained Orca comms events."""
    if not isinstance(agents, list) or not agents or not isinstance(events, list) or not events:
        return []
    from ce_work import live_feed

    by_id: dict[str, str] = {}
    by_coordinator_run: dict[str, str] = {}
    by_dispatch: dict[str, str] = {}
    seen_ids: set[str] = set()
    seen_coord_runs: set[str] = set()
    seen_dispatches: set[str] = set()
    ambiguous_ids: set[str] = set()
    gone_nodes: set[str] = set()
    node_info: dict[str, dict] = {}

    def index_unique(index: dict[str, str], seen: set[str], key: str, cid: str) -> None:
        if not key:
            return
        if key in seen:
            if index.get(key) != cid:
                index.pop(key, None)
        else:
            seen.add(key)
            index[key] = cid

    for row in agents:
        if not isinstance(row, dict):
            continue
        raw_role = _text(row.get('role')).strip().lower()
        if raw_role == 'concierge':
            continue
        raw_node = _agents_log_exact_id(row.get('node'), row.get('id'))
        if not raw_node:
            continue
        mapped_role = _AGENTS_LOG_ROLE_MAP.get(raw_role, 'builder')
        cid = 'director' if (mapped_role == 'director' and (raw_node == 'director' or _AGENTS_LOG_ROLE_DIR_RE.fullmatch(raw_node))) else raw_node
        if cid in node_info:
            ambiguous_ids.add(cid)
            continue
        status_low = _text(row.get('st') or row.get('status') or row.get('state')).strip().lower()
        seat_abs = row.get('seat_absence')
        gone = status_low == 'gone' or (isinstance(seat_abs, dict) and seat_abs.get('absent') is True)
        (
            _is_resident,
            resident_unproved,
            dispatch_invalid,
            roster_enriched_only,
            dispatch_str,
            all_dispatch_str,
        ) = _agents_log_row_proof(row, raw_node=raw_node)
        raw_run = _text(row.get('run')).strip()
        run = raw_run if _AGENTS_LOG_RUN_ID_RE.fullmatch(raw_run) else ''
        handle = _text(row.get('handle') or row.get('terminal')).strip()
        analyst_helper = row.get('assigned_role') == 'helper' and isinstance(row.get('analyst_worker_status'), str)
        known_role = '' if (row.get('role') == 'helper' and (not row.get('assigned_role') or analyst_helper)) else _agents_log_known_role(row.get('role'))
        project = _text(row.get('project')).strip()
        node_info[cid] = {
            'raw_node': raw_node,
            'role': known_role,
            'run': run,
            'dispatch': dispatch_str,
            'all_dispatch': all_dispatch_str,
            'dispatch_invalid': dispatch_invalid,
            'resident_unproved': resident_unproved,
            'roster_enriched_only': roster_enriched_only,
            'handle': handle,
            'gone': gone,
        }
        if gone:
            gone_nodes.add(cid)
        index_unique(by_id, seen_ids, cid, cid)
        index_unique(by_id, seen_ids, raw_node, cid)
        if mapped_role == 'lead' and project:
            index_unique(by_id, seen_ids, 'lead:' + project, cid)
        if mapped_role == 'coordinator' and run:
            index_unique(by_coordinator_run, seen_coord_runs, run, cid)
        if dispatch_str:
            index_unique(by_dispatch, seen_dispatches, dispatch_str, cid)

    if not node_info:
        return []

    rows: list[list] = []
    seen_keys: set[str] = set()
    now_ok = now is not None and status._dated(now)

    for ev in reversed(events):
        if not isinstance(ev, dict):
            continue
        seq = ev.get('seq')
        if type(seq) is not int or seq < 0:
            continue
        raw_id = ev.get('id')
        if raw_id is not None:
            if not isinstance(raw_id, str) or _AGENTS_LOG_CTRL_RE.search(raw_id) or raw_id != raw_id.strip() or len(raw_id) > 128:
                continue
            ev_id = raw_id
        else:
            ev_id = ''
        dedup_key = ev_id if ev_id else f'seq:{seq}'
        seq_key = f'seq:{seq}'
        if dedup_key in seen_keys or seq_key in seen_keys:
            continue

        parsed_ts = _step_timestamp(ev.get('ts'))
        if parsed_ts is None:
            continue
        ts_ep = parsed_ts.timestamp()
        if not _bounded_dated(ts_ep, upper=10**11) or ts_ep <= 10**9:
            continue
        if now_ok and ts_ep > now:
            continue
        hhmm = dt.datetime.fromtimestamp(ts_ep, CHINA).strftime('%H:%M')

        raw_kind = ev.get('kind')
        if not isinstance(raw_kind, str) or raw_kind not in _AGENTS_LOG_KIND_MAP:
            continue
        meta = ev.get('meta')
        if meta is not None and not isinstance(meta, dict):
            continue
        meta = meta or {}
        verdict = _text(meta.get('verdict')).strip().upper()
        if verdict == 'PASS':
            display_kind = 'PASS'
        elif verdict in ('FAIL', 'CHANGES', 'CHANGES_REQUESTED'):
            display_kind = 'FAIL'
        else:
            display_kind = _AGENTS_LOG_KIND_MAP[raw_kind]
        direction = '↓' if display_kind == 'dispatch' else '↑'

        raw_summary = ev.get('summary')
        if raw_summary is not None and not isinstance(raw_summary, str):
            continue
        summary = live_feed.scrub_subject(raw_summary or '', live_feed.SUMMARY_MAX)

        is_downward = display_kind == 'dispatch'
        is_synth_launch = (
            ev.get('source') == 'orca_dispatch'
            and raw_kind == 'dispatch'
            and is_downward
        )
        # Regular mail's top-level meta.dispatch_id describes sender only; synthesized launches describe target.
        meta_dispatch_applies = is_synth_launch if is_downward else (ev.get('source') != 'orca_dispatch')

        ep = ev.get('to') if is_downward else ev.get('from')
        if not isinstance(ep, dict):
            continue
        ep_id = _agents_log_exact_id(ep.get('id'), ep.get('node'))
        if not ep_id or ep_id.lower() in ('system', 'owner', 'concierge'):
            continue
        ep_dispatch = _agents_log_dispatch_evidence(ep_id, ep.get('dispatch_id'))
        if ep_dispatch is None:
            continue
        m_coord = _AGENTS_LOG_COORDINATOR_RUN_RE.fullmatch(ep_id)
        run_from_id = m_coord.group(1) if m_coord else ''
        ep_run = _agents_log_exact_id(run_from_id, ep.get('run_id'), ep.get('run'))
        if ep_run is None or (ep_run and not _AGENTS_LOG_RUN_ID_RE.fullmatch(ep_run)):
            continue
        meta_run = meta.get('run_id')
        if meta_run is not None and meta_run != '':
            if not isinstance(meta_run, str) or not _AGENTS_LOG_RUN_ID_RE.fullmatch(meta_run):
                continue
            if ep_run and ep_run != meta_run:
                continue
        effective_run = ep_run or (meta_run if isinstance(meta_run, str) else '')
        meta_dispatch = meta.get('dispatch_id')
        if meta_dispatch is not None and meta_dispatch != '':
            if not isinstance(meta_dispatch, str) or not _AGENTS_LOG_DISPATCH_ID_RE.fullmatch(meta_dispatch):
                continue
            if meta_dispatch_applies and ep_dispatch and ep_dispatch != meta_dispatch:
                continue
        else:
            meta_dispatch = ''

        m_ctx = _AGENTS_LOG_DISPATCH_CTX_RE.fullmatch(ep_id)
        alias_role = m_ctx.group(1) if m_ctx else ''
        supplied_role = ep.get('role')
        if supplied_role is not None and not isinstance(supplied_role, str):
            continue
        supplied_role = supplied_role or ''
        if alias_role and supplied_role and alias_role != supplied_role:
            continue
        role_raw = alias_role or supplied_role
        if ep_dispatch and role_raw and role_raw not in _AGENTS_LOG_ROLE_MAP:
            continue
        ep_role = _agents_log_known_role(role_raw)

        exact = by_coordinator_run.get(run_from_id) if run_from_id else by_id.get(ep_id)
        if ep_id and not exact and (run_from_id or ep_id in seen_ids or not m_ctx):
            continue
        from_dispatch = by_dispatch.get(ep_dispatch) if ep_dispatch else None
        if ep_dispatch and (not from_dispatch or (exact and exact != from_dispatch)):
            continue
        target = exact or from_dispatch
        if not target:
            continue
        info = node_info.get(target)
        if (not info or info['dispatch_invalid'] or info['resident_unproved'] or info['roster_enriched_only']
                or target in ambiguous_ids or target in gone_nodes
                or (info['dispatch'] and by_dispatch.get(info['dispatch']) != target)
                or (info['dispatch'] and ep_role and info['role'] and info['role'] != ep_role)
                or (effective_run and info['run'] and info['run'] != effective_run)):
            continue
        if info['dispatch']:
            if meta_dispatch_applies and meta_dispatch and meta_dispatch != info['dispatch']:
                continue
            if not ep_dispatch and not (meta_dispatch_applies and meta_dispatch):
                continue
        if 'observed_handle' not in ep:
            continue
        obs_handle = live_feed._observed_terminal_handle(ep.get('observed_handle'))
        if not obs_handle or not info['handle'] or obs_handle != info['handle']:
            continue

        seen_keys.add(dedup_key)
        seen_keys.add(seq_key)
        rows.append([hhmm, target, display_kind, direction, summary, dedup_key, seq])
        if len(rows) >= AGENTS_LOG_CAP:
            break
    return rows


def _current_pool_routability(evidence, now):
    from ce_work.projection import POOLS

    evidence = status._dict(evidence)
    observed = evidence.get('observed_at')
    if not _bounded_dated(observed, upper=now) or now >= observed + status.MAX_AGE:
        return None
    pools = {}
    for pool, row in status._dict(evidence.get('pools')).items():
        row = status._dict(row)
        state, deadline = row.get('state'), row.get('fresh_until')
        if (pool in POOLS and state in ('routable', 'held')
                and _bounded_dated(deadline, upper=observed + status.MAX_AGE) and now < deadline):
            pools[pool] = {'state': state, 'fresh_until': deadline}
    return {'observed_at': observed, 'pools': pools} if pools else None


def _fill_helper_tab_title_routes(agents, *, stale=False):
    """Fill helper rows lacking a projection route from their Orca tab/terminal title."""
    if stale:
        return list(agents)
    from ce_work import projection as _om_proj

    out = []
    for row in agents:
        if (not isinstance(row, dict)
                or row.get('role') not in ('helper', 'coordinator', 'director', 'lead')
                or row.get('unparented') is True
                or _text(row.get('model'))
                or _text(row.get('effort'))):
            out.append(row)
            continue
        title_model = title_effort = ''
        for title_field in (row.get('terminal_title'), row.get('tab_title')):
            t_model, t_effort = _parse_title_route(title_field)
            if t_model or t_effort:
                title_model, title_effort = t_model, t_effort
                break
        if not title_model and not title_effort:
            out.append(row)
            continue
        base_model, eff_norm = _om_proj.split_model_effort(title_model, title_effort)
        effort = eff_norm or title_effort
        agent_norm = ce_agents.normalize(_text(row.get('agent') or row.get('kind')))
        updated = dict(row)
        updated['model'] = base_model
        updated['effort'] = effort
        updated['pool'] = _om_proj.pool_of(agent_norm, base_model)
        updated['model_short'] = _om_proj.model_chip(base_model, effort, agent_norm)
        updated['model_source'] = _text(row.get('model_source')) or 'Orca tab title'
        out.append(updated)
    return out


def _agents_page(admin, now):
    """Read the agent inventory and its linked work from one immutable board observation."""
    found, at = _cached(admin)
    stale = at is None or not 0 <= now - at <= status.MAX_AGE
    build = {'snapshot_at': at, 'records_at': _iso(at) if at is not None else '',
             'at': _iso(now), 'stale': stale, 'agent_map': True,
             'role_evidence': _view_role_evidence(found.get('role_evidence'), now, stale=stale)}
    agents = _page_agents([row for row in _list(found.get('agents')) if isinstance(row, dict)], build)
    return {'agents': agents, 'work': _list(found.get('work')), 'build': [build],
            'pool_routability': found.get('pool_routability')}


def _agent_wait(row, work, reviewing):
    if row.get('role') != 'coordinator' or row.get('status') not in ('idle', 'waiting', 'quiet', 'unknown'):
        return ''
    states = (work.get('lane'), work.get('work_state'), work.get('report_state'))
    if any(state in ('you', 'needs-you') for state in states):
        return 'j3w1 card'
    if 'in-review' in states or reviewing:
        return 'review'
    for field in ('report_blocker', 'report_reason', 'work_blocker', 'next'):
        if re.search(r'\b(?:waiting (?:for|on)|blocked (?:by|on)) (?:the )?(?:\w+[ -]){0,3}gate\b',
                     _text(work.get(field)), re.I):
            return 'gate'
    return ''


def tab_page(admin, clock, tab, *, native_halted=False, roster_path=None, orca_db=None, comms_path=None):
    """Read only the additional fields a tab uses. The mounted Now board keeps its live cards."""
    if tab == 'agents':
        now = clock()
        page = _agents_page(admin, now)
        build, = page['build']
        observation = {key: build[key] for key in ('snapshot_at', 'stale') if key in build}
        observation['complete_tree'] = True
        observation['board_at'] = build.get('snapshot_at')
        if observation.get('stale') is True:
            observation['roster_unavailable'] = True
        agents = list(page['agents'])
        if observation.get('stale') is not True:
            from ce_work import live_feed, wake

            if roster_path is not None:
                rpath = Path(roster_path)
            else:
                store_root = getattr(getattr(admin, 'store', None), 'root', None)
                if store_root is None:
                    rpath = None
                elif Path(store_root) != (c.VAR / 'admin'):
                    rpath = Path(store_root).parent / 'monitor' / 'roster.json'
                else:
                    rpath = live_feed.ROSTER_PATH
            if rpath is not None:
                odb = Path(orca_db) if orca_db is not None else live_feed.ORCA_DB_PATH
                roster_doc = wake.read_display_roster(rpath, orca_db=odb)
                observation['roster_unavailable'] = roster_doc is None
                agents = _merge_pod_worker_tab_rows(agents, roster_doc)
                roster_at = _seconds(status._dict(roster_doc).get('at'))
                observation['roster_at'] = roster_at
                cached_at = build.get('snapshot_at')
                if roster_at is not None and roster_at > (cached_at or 0):
                    observation['snapshot_at'] = roster_at
        agents = _fill_helper_tab_title_routes(
            agents, stale=observation.get('stale') is True,
        )
        # Card titles and waits use linked work from the same observation.
        references = set()
        by_work = {row['id']: row for row in page['work'] if isinstance(row, dict) and 'id' in row}
        reviewing = {a.get('parent') for a in agents if a.get('role') == 'reviewer'
                     and a.get('status') in ('working', 'silent', 'review', 'queued', 'starting')}
        for agent in agents:
            ids = [agent.get('issue'), agent.get('node')]
            if project := agent.get('project'):
                names = (re.search(r'\(#([1-9][0-9]*)\)', _text(agent.get('where'))),
                         re.match(r'^issue-([1-9][0-9]*)(?:-|$)', _text(agent.get('title'))),
                         re.search(r'[·│|]\s*#([1-9][0-9]*)(?:\s|$)', _text(agent.get('tab_title'))))
                ids.extend(project + '#' + name[1] for name in names if name)
            work = next((by_work[ident] for ident in ids if ident in by_work), {})
            if not agent.get('issue') and ROW_ID.fullmatch(_text(work.get('id'))):
                agent.update(issue=work['id'], issue_title=_text(work.get('title') or work.get('item')))
            if observation.get('stale') is False and (reason := _agent_wait(
                    agent, work, agent.get('node') in reviewing)):
                agent['wait_reason'] = reason
            references.update(ids)
        result = {'agents': agents, 'work': [
            {'id': ident, 'item': _text(row.get('title') or row.get('item'))}
            for ident, row in by_work.items() if ident in references],
            'build': observation}
        if _wire(result, field='tab') > REPLY_BYTES:
            raise Refused('Agents snapshot exceeds the reply limit.')
        if not native_halted and observation.get('stale') is False:
            from ce_work import live_feed

            evidence = _current_pool_routability(page.get('pool_routability'), now)
            if evidence is not None:
                result['pool_routability'] = evidence
                if _wire(result, field='tab') > REPLY_BYTES:
                    result.pop('pool_routability')
            if comms_path is not None:
                cpath = Path(comms_path)
            elif roster_path is not None:
                cpath = Path(roster_path).with_name('comms.ndjson')
            else:
                store_root = getattr(getattr(admin, 'store', None), 'root', None)
                if store_root is None:
                    cpath = None
                elif Path(store_root) != (c.VAR / 'admin'):
                    cpath = Path(store_root).parent / 'monitor' / 'comms.ndjson'
                else:
                    cpath = live_feed.COMMS_PATH
            if cpath is not None:
                events = live_feed.read_events_tail(cpath, limit=live_feed.RING_MAX)
                log_rows = _agents_log_rows(agents, events, now=clock())
                if log_rows:
                    result['log'] = log_rows
                    while log_rows and _wire(result, field='tab') > REPLY_BYTES:
                        log_rows.pop()
                    if not log_rows:
                        result.pop('log', None)
        return result

    found, at = _cached(admin)
    stale = at is None or not 0 <= clock() - at <= status.MAX_AGE
    observation = {'snapshot_at': at, 'stale': stale}
    if tab == 'usage':
        return {'build': {**observation, 'usage': None if stale else found.get('usage')}}
    raise Refused(f'Unknown Workboard tab: {tab}')


def _owner_answers(admin, who, peer, clock):
    facts = status._dict(getattr(peer, 'initial', None))
    cgroup, nnp = facts.get('cgroup'), facts.get('nnp')
    if (who.get('kind') != 'owner-question-view' or facts.get('who') != who or type(nnp) is not int or nnp != 1
            or not isinstance(cgroup, str) or cgroup not in OWNER_ANSWER_CGROUPS):
        raise Refused('Stored owner answers require the private Browser Controller.')

    # Keep whole rows within the socket envelope. Coverage describes evidence, even when the display is capped.
    result = status.stored_owner_answers(admin.store, clock=clock)
    rows, result['answers'] = result['answers'], []
    result['omitted_answers'] += len(rows)
    for row in rows[:OWNER_ANSWER_LIMIT]:
        result['answers'].append(row)
        result['omitted_answers'] -= 1
        if _wire(result, field='answers') > REPLY_BYTES:
            result['answers'].pop()
            result['omitted_answers'] += 1
    peer.check()
    return {'ok': True, 'answers': result}


def internal(admin, req, who, peer, *, clock=time.time):
    """The owner-request socket's board operations: a read for any verified peer, writes for j3w1 and the Director."""
    if who.get('kind') not in ('orca-question', 'owner-question-view') or peer is None:
        raise Refused('The board is read and written only through the authenticated owner-request endpoint.')
    peer.check()
    op = req.get('op')
    try:
        if op == 'board.read':
            c.checked_keys(req, {'v', 'op'}, {'part', 'initial'})
            part = req.get('part', 'board')
            if part == 'answers':
                c.checked_keys(req, {'v', 'op', 'part'})
                return _owner_answers(admin, who, peer, clock)
            tab = part.removeprefix('tab-') if isinstance(part, str) and part.startswith('tab-') else None
            if part not in ('board', 'details', 'page', 'first', 'now') and tab not in PAGE_TABS:
                raise Refused('A board read names part board, details or page. The initial HTML uses first.')
            initial = req.get('initial', False)
            if type(initial) is not bool or initial and part != 'page':
                raise Refused('Only a page read can request the initial snapshot.')
            if part == 'first':
                return {'ok': True, 'first': first_work_view(admin, clock())}
            if part == 'now':
                page = _page_read(admin, clock, initial=False, tab_observation=True)
                now_out = now_page(page, clock())
                return {'ok': True, 'board': now_out}
            if tab in PAGE_TABS:
                return {'ok': True, 'tab': tab_page(admin, clock, tab)}
            found = _page_read(admin, clock, initial=initial) if part == 'page' else view(admin, now=clock(), part=part)
            return {'ok': True, 'board': found}
        if op == 'board.step':
            by = writer(admin, req, who, peer)
            peer.check()
            return _step_change(admin, req, by, clock())
    except Refused:
        raise
    except (ValueError, KeyError, TypeError) as error:
        raise Refused('Malformed board request: ' + str(error)[:200]) from None
    raise Refused('Unknown board operation.')


# ---------- the Workboard page's datasets: the view in the page's own fields ----------
# The original OS page reads the field names, types and words of the builder it was made for;
# /om and the local diagnostic build use this same conversion. A field without an OS source is empty, never guessed.
PAGE_STAGE = {'you': 'you', 'now': 'working', 'paused': 'paused', 'next': 'next', 'later': 'backlog', 'done': 'done',
              'unknown': 'next'}     # unknown: never backlog ("not started"): a waiting row whose blocker names the gap
PAGE_STATUS = {'you': 'Waiting on you', 'now': 'Working', 'paused': 'Paused', 'next': 'Queued', 'later': 'Open',
               'done': 'Done', 'unknown': 'Waiting'}
PAGE_STEP = ('id', 'title', 'why', 'parts', 'from', 'created', 'status', 'order', 'notes', 'blocker', '_updated')
DETAIL_FIELDS = ('about', 'eta', 'solves', 'why', 'done_when')
WHO_ROLES = ('director', 'coordinator', 'security', 'fixer', 'tester', 'implementer', 'reviewer', 'lead')
TAB_STATUS = {
    'working': 'working', 'finishing': 'working', 'waiting': 'waiting', 'idle': 'idle', 'done': 'idle',
    'resting': 'idle', 'prompt': 'idle', 'advising': 'idle', 'queued': 'queued', 'starting': 'queued',
    'ended': 'idle', 'paused': 'idle', 'stopping': 'idle', 'stopped': 'idle',
}   # any other state: quiet, the page's "look at it"
ROLE_RANK = {'director': 0, 'lead': 1, 'analyst': 2, 'coordinator': 3}


def page(view):
    """The page's work, releases, agents, steps and build rows from one board view (`board.read`)."""
    build = next((row for row in _list(view.get('build')) if isinstance(row, dict)), {})
    work = _page_work([row for row in _list(view.get('work')) if isinstance(row, dict)], build)
    agents = _page_agents([row for row in _list(view.get('agents')) if isinstance(row, dict)], build)
    steps = [row for row in _list(view.get('steps')) if isinstance(row, dict)]
    seen_ids = set()
    for row in steps:
        ident = row.get('id')
        if not isinstance(ident, str) or ident in seen_ids:
            raise Refused('The board file is malformed; nothing was changed.')
        seen_ids.add(ident)
    dev_version, dev_commit = _step_dev_release(build.get('release_history'), stale=build.get('stale') is not False)
    return {'work': work, 'releases': _page_releases([row for row in _list(view.get('releases')) if isinstance(row, dict)]),
            'agents': agents, 'steps': [_page_step(row, dev_version, dev_commit=dev_commit) for row in steps],
            'build': [_page_build(build, work, agents, steps)]}


def _text(value):
    return value if isinstance(value, str) else ''


def _page_work(rows, build):
    """One page row per OS row (its own fields kept beside the page's), then one notice per reading gap."""
    incomplete = _list(build.get('incomplete'))
    out = []
    for row in rows:
        lane = row.get('lane') if row.get('lane') in PAGE_STAGE else 'unknown'
        number, url = row.get('number') if type(row.get('number')) is int else None, _text(row.get('url'))
        ident, repo = _text(row.get('id')), _text(row.get('repo'))
        kind = ('operation' if row.get('kind') == 'operation' else 'issue' if number is not None and ROW_ID.fullmatch(ident)
                else 'pr' if '/pull/' in url else 'step')
        closed = _text(row.get('closed_at')) if lane == 'done' else ''
        next_line = _text(row.get('next'))
        if lane == 'later' and not next_line:
            next_line = 'This snapshot predates the repository lead lookup'
        # An unread source that places the row is the row's blocker; its next line already says what is unknown.
        blocker = ''
        if lane == 'unknown':
            blocker = ('Pod' if 'pod' in incomplete or 'pod:' + repo in incomplete else 'A source that places it') \
                + ' could not be read'
        settlement = row.get('settle') is True and st.OP_ID.fullmatch(ident)
        if settlement:
            blocker = 'the operation outcome is unknown'
        if lane == 'now' and row.get('work_blocker'):
            blocker = _text(row['work_blocker'])
        state = row.get('work_state')
        report = row.get('report_state')
        if report in ('blocked', 'in-review', 'needs-you'):
            if state not in ('blocked', 'in-review', 'needs-you') or row.get('report_at', 0) >= row.get('work_at', 0):
                state = report
        stalled_text = _text(row.get('stalled')).strip()
        current = (
            'Stalled' if lane == 'now' and stalled_text
            else 'Idle' if lane == 'now' and row.get('idle_reason')
            else None
        )
        if lane == 'done' and row.get('operation_outcome') in ('failed', 'interrupted'):
            current = row['operation_outcome'].title()
        if lane == 'now' and not current:
            current = ('Silent' if row.get('silent_short') and not build.get('stale') else
                       {'blocked': 'Blocked', 'in-review': 'In review', 'needs-you': 'Needs you'}.get(state))
            if not current and row.get('activity') == 'explained':
                current = 'Waiting'
            if not current and row.get('activity') not in (None, 'working'):
                current = 'Unknown'
        if lane == 'unknown' and row.get('activity') == 'unknown':
            current = 'Unknown'
        converted = _work_row(ident, kind, repo, number, _text(row.get('title')), lane, url,
                              'You' if lane == 'you' else _text(row.get('who')).strip() or '—',
                              next_line, blocker, closed, status=current)
        if current in ('Silent', 'Stalled') or current == 'Waiting' and lane == 'now':
            converted['stage'] = 'paused'
        if stalled_text:
            converted['stalled'] = stalled_text
        elif current == 'Unknown':
            converted['stage'] = 'next'
            if lane == 'now' and not blocker:
                converted['next'] = ''
        if 'issue_why' in row:
            converted['why'] = status.issue_why(row['issue_why'])
        if settlement:
            converted['settle_command'] = _settle_command(ident)
        if kind == 'operation':
            converted['about'] = ('OS operation outcome' if row.get('operation_outcome')
                                  else 'OS operation settlement')
        review_tag = _text(row.get('review_tag')) or _text(row.get('review_independence'))
        if review_tag:
            converted['review_tag'] = review_tag
        shown = dict(row, **converted)
        # The queue uses the existing row fields. A verified hold refers to that row's blocked report.
        if (build.get('stale') or lane not in ('now', 'paused') or row.get('disposition') in ('released', 'superseded')
                or row.get('work_state') in ('done', 'superseded')):
            shown.pop('pod_objective', None)
            shown.pop('pod_hold', None)
        out.append(shown)
    for index, gap in enumerate(_list(build.get('gaps')), 1):
        out.append(_work_row('gap:' + str(index), 'step', '', None, line(gap, 200), 'next', '', 'OS',
                             'Report only: a gap in what OS could read or show, so the board may be incomplete',
                             '', '', status='Notice'))
    return out


def _work_row(ident, kind, repo, number, item, lane, url, who, next_line, blocker, closed, status=None):
    row = {'id': ident, 'kind': kind, 'repo': repo, 'number': number, 'item': item,
           'stage': 'idle' if status == 'Idle' else PAGE_STAGE[lane],
           'status': status or PAGE_STATUS[lane], 'who': who, 'release': '—', 'next': next_line, 'labels': '', 'url': url,
           'updated': '', 'age_days': None, 'state': 'closed' if lane == 'done' else 'open', 'closed': closed[:10],
           'closed_at': closed, 'idle_hours': None, 'stalled': '', 'tabs': '', 'order': 0, 'track': '', 'track_why': '',
           'blocker': blocker, 'from': '', 'created': '', 'why': ''}
    row['who_role'], row['who_kind'], row['who_short'] = _who(who)
    word = row['status'].lower()
    row['eta_chip'] = ('' if lane == 'done' else (blocker if len(blocker) <= 26 else 'waits') if blocker
                       else word if word in ('queued', 'planned', 'waiting', 'notice', 'idle') else '')
    return row


def _who(who):
    """who_role, who_kind and who_short from the row's who words, as the page's first builder read them."""
    if who in ('', '—'):
        return '', '', ''
    lower = who.lower()
    if lower in ('you', 'j3w1'):
        return '', '', 'j3w1'
    kind = re.search(r'\b(claude|codex|hermes|antigravity|agy)\b', lower)
    return next((k for k in WHO_ROLES if k in lower), ''), ce_agents.normalize(kind.group(1)) if kind else '', who


def _page_releases(rows):
    """Each product has its own version and evidence, even if the numbers happen to coincide."""
    result = []
    for row in rows:
        host, product = row.get('id'), row.get('product')
        version = status._version(row.get('version'))
        if not version or (host, product) not in (('dev', 'OS'), ('edge', 'ce-edge')):
            continue
        if host == 'edge':
            if row.get('read') != 'observed by edge.health' or not status._record_time(row.get('at')):
                continue
            detail = 'Gateway version observed by edge.health'
        else:
            detail = 'Installed on dev (' + _text(row.get('read')) + ')'
        result.append({'id': product + ' ' + version, 'version': version, 'product': product,
                       'date': '', 'at': _text(row.get('at')), 'summary': detail, 'contains': detail,
                       'issues': '', 'dev': 'Installed' if host == 'dev' else ''})
    return result


_DISPLAY_STATE_MAP = {
    'working': 'working',
    'finishing': 'working',
    'silent': 'working',
    'review': 'review',
    'in-review': 'review',
    'you': 'you',
    'waiting': 'you',
    'needs-you': 'you',
    'waiting-on-j3w1': 'you',
    'finished': 'finished',
    'done': 'finished',
    'delivered': 'finished',
    'failed': 'failed',
    'queued': 'queued',
    'starting': 'queued',
    'idle': 'idle',
    'resting': 'idle',
    'prompt': 'idle',
    'advising': 'idle',
    'parked': 'idle',
    'paused': 'idle',
    'sleep': 'idle',
    'sleeping': 'idle',
    'stopping': 'idle',
    'stopped': 'idle',
    'ended': 'idle',
    'blocked': 'idle',
    'gone': 'idle',
    'service_stopped': 'idle',
}


def _display_state(status_value, *, seat_absence=False, lab=False):
    if seat_absence:
        return None
    key = _text(status_value).lower()
    if not key or key == 'unknown' or (lab and key == 'quiet'):
        return None
    return _DISPLAY_STATE_MAP.get(key)


def _valid_state_since(value, *, now=None):
    parsed = _step_timestamp(value)
    if parsed is None:
        return None
    ts = parsed.timestamp()
    if not _bounded_dated(ts, upper=10**11) or ts <= 10**9:
        return None
    if now is not None and status._dated(now) and ts > now:
        return None
    return value


def _orca_activity_state_since(activity, now):
    """Return `(state_since_iso, display_state)` from a verified Orca pane activity dict, else None."""
    if not isinstance(activity, dict) or not status._dated(now):
        return None
    act_state = activity.get('state')
    if not isinstance(act_state, str) or act_state not in (status.STATES | {'idle', 'done'}) - {'unknown'}:
        return None
    disp = _display_state(act_state)
    if disp is None:
        return None
    started = activity.get('stateStartedAt')
    if not _bounded_dated(started, upper=now * 1000) or started <= 10**12:
        return None
    return _iso(started / 1000), disp


def _holder_terminal_proof(pane, runtime, path, item, *, record=False):
    """Extract exact holder identity required to cross-check role_evidence timing against terminal inventory."""
    if not isinstance(pane, dict) or not isinstance(runtime, str) or not runtime:
        return None
    handle = pane.get('handle')
    tab, leaf = pane.get('tabId'), pane.get('leafId')
    incarnation = pane.get('incarnationId')
    wt = pane.get('worktreePath')
    agent_norm = ce_agents.normalize(pane.get('agentIdentity'))
    if (not all(isinstance(v, str) and v for v in (handle, tab, leaf, incarnation, wt, path))
            or wt != path or agent_norm not in ce_agents.AGENTS):
        return None
    if record and (handle != item.get('terminal') or incarnation != item.get('incarnation')):
        return None
    pty = pane.get('ptyId')
    return {
        'runtime': runtime,
        'handle': handle,
        'tab': tab,
        'leaf': leaf,
        'pane_key': tab + ':' + leaf,
        'incarnation': incarnation,
        'pty': pty if isinstance(pty, str) else '',
        'worktree': wt,
        'agent': agent_norm,
    }


def _index_terminal_evidence(terminal_evidence):
    """Index a complete same-runtime local terminal inventory for unique holder cross-checks."""
    if not isinstance(terminal_evidence, dict) or terminal_evidence.get('complete') is not True:
        return None
    runtime = terminal_evidence.get('runtime')
    terminals = terminal_evidence.get('terminals')
    if (not isinstance(runtime, str) or not runtime
            or not isinstance(terminals, list) or not all(isinstance(t, dict) for t in terminals)):
        return None
    handle_counts, incarnation_counts, pane_counts, pane_key_counts = {}, {}, {}, {}
    for terminal in terminals:
        raw_handle = terminal.get('handle')
        if isinstance(raw_handle, str) and raw_handle:
            handle_counts[raw_handle] = handle_counts.get(raw_handle, 0) + 1
        raw_inc = terminal.get('incarnationId')
        if isinstance(raw_inc, str) and raw_inc:
            incarnation_counts[raw_inc] = incarnation_counts.get(raw_inc, 0) + 1
        raw_tab, raw_leaf = terminal.get('tabId'), terminal.get('leafId')
        seen_pks = set()
        if isinstance(raw_tab, str) and raw_tab and isinstance(raw_leaf, str) and raw_leaf:
            pane_counts[(raw_tab, raw_leaf)] = pane_counts.get((raw_tab, raw_leaf), 0) + 1
            seen_pks.add(raw_tab + ':' + raw_leaf)
        raw_pk = terminal.get('paneKey')
        if isinstance(raw_pk, str) and raw_pk:
            seen_pks.add(raw_pk)
        for pk in seen_pks:
            pane_key_counts[pk] = pane_key_counts.get(pk, 0) + 1
    return runtime, terminals, handle_counts, incarnation_counts, pane_counts, pane_key_counts


def _terminal_matches_holder(proof, terminal_index):
    """True only when a complete same-runtime terminal list has exactly one matching connected endpoint."""
    if terminal_index is None or not isinstance(proof, dict):
        return False
    runtime, terminals, handle_counts, incarnation_counts, pane_counts, pane_key_counts = terminal_index
    if (proof.get('runtime') != runtime
            or handle_counts.get(proof.get('handle')) != 1
            or incarnation_counts.get(proof.get('incarnation')) != 1
            or pane_counts.get((proof.get('tab'), proof.get('leaf'))) != 1
            or pane_key_counts.get(proof.get('pane_key')) != 1):
        return False
    matches = 0
    proof_pty = proof.get('pty') or ''
    for terminal in terminals:
        term_pty = terminal.get('ptyId') if isinstance(terminal.get('ptyId'), str) else ''
        raw_pk = terminal.get('paneKey')
        if (terminal.get('executionHostId') == 'local'
                and terminal.get('connected') is True
                and terminal.get('orphaned') is False
                and terminal.get('handle') == proof['handle']
                and terminal.get('tabId') == proof['tab']
                and terminal.get('leafId') == proof['leaf']
                and (not isinstance(raw_pk, str) or not raw_pk or raw_pk == proof['pane_key'])
                and terminal.get('incarnationId') == proof['incarnation']
                and (not (proof_pty or term_pty) or term_pty == proof_pty)
                and terminal.get('worktreePath') == proof['worktree']
                and _same_supported_agent(terminal.get('agentIdentity'), proof['agent'])):
            matches += 1
    return matches == 1


def _attach_verified_state_since(agents, native_state_since, *, terminal_evidence=None):
    """Attach verified native Orca state_since pairs onto unique agent rows; fail closed on duplicates or terminal mismatch."""
    terminal_index = _index_terminal_evidence(terminal_evidence)
    id_counts = {}
    for row in agents:
        if isinstance(row, dict):
            ident = _text(row.get('id'))
            if ident:
                id_counts[ident] = id_counts.get(ident, 0) + 1
    for row in agents:
        if not isinstance(row, dict):
            continue
        ident = _text(row.get('id'))
        if not ident or id_counts.get(ident) != 1:
            row.pop('state_since', None)
            row.pop('_state_since_state', None)
            continue
        if ident.startswith('role:') or ident in native_state_since:
            row.pop('state_since', None)
            row.pop('_state_since_state', None)
            entry = native_state_since.get(ident)
            if (isinstance(entry, tuple) and len(entry) == 2
                    and entry[0] is not None and _terminal_matches_holder(entry[1], terminal_index)):
                row['state_since'], row['_state_since_state'] = entry[0]


def _filter_board_agent_timing(agents, build):
    """Strip internal timing bindings from raw board.read agents and allowlist only effective fresh state_since."""
    dict_rows = [row for row in agents if isinstance(row, dict)]
    effective_since = {}
    if not build.get('stale') and dict_rows:
        id_counts = {}
        for row in dict_rows:
            ident = _text(row.get('id'))
            if ident:
                id_counts[ident] = id_counts.get(ident, 0) + 1
        for node in _page_agents(dict_rows, build):
            ident = _text(node.get('node'))
            if ident and id_counts.get(ident) == 1 and 'state_since' in node:
                effective_since[ident] = node['state_since']
    filtered = []
    for row in agents:
        if not isinstance(row, dict):
            filtered.append(row)
            continue
        agent = {key: value for key, value in row.items() if key not in ('state_since', '_state_since_state')}
        ident = _text(agent.get('id'))
        if ident in effective_since:
            agent['state_since'] = effective_since[ident]
        filtered.append(agent)
    return filtered


def _unproved_working(row, output_known):
    from ce_shared_fmt import AGENT_STATES

    report = status._dict(row.get('reported_status'))
    state = report.get('state')
    if state in AGENT_STATES and state != 'working':
        return state, {'status_source': 'reported', 'status_reason': _text(report.get('note'))}
    if output_known:
        return 'silent', {'status_source': 'output-age',
                          'status_reason': 'Orca reports working, with no terminal output for more than 10 minutes.'}
    return 'unknown', {'status_source': 'output-age', 'status_reason': 'Recent terminal output could not be verified.'}


def _page_agents(rows, build):
    """The page's agent tree from OS's agent rows: the Director, its leads, then each lead's other agents, grouped
    by worktree (a worker in an identified coordinator's worktree would hang under it)."""
    nodes = []
    agent_map = build.get('agent_map') is True
    records_at = _seconds(build.get('records_at'))
    as_of = records_at or _seconds(build.get('at'))
    now = _seconds(build.get('at')) or as_of
    fresh_absence = (
        build.get('stale') is False
        and records_at is not None
        and (now is None or 0 <= now - records_at <= status.MAX_AGE)
    )
    absent_roles = {}
    if fresh_absence:
        evidence_counts = {}
        for entry in _list(build.get('role_evidence')):
            if isinstance(entry, dict) and isinstance(entry.get('id'), str) and entry['id']:
                evidence_counts[entry['id']] = evidence_counts.get(entry['id'], 0) + 1
        for entry in _list(build.get('role_evidence')):
            if not isinstance(entry, dict):
                continue
            ev_id = entry.get('id')
            if (not isinstance(ev_id, str) or not ev_id.startswith('role:')
                    or evidence_counts.get(ev_id) != 1):
                continue
            if (entry.get('assigned_role') in ('director', 'lead')
                    and entry.get('configured_state') == 'running'
                    and status._dict(entry.get('holder')).get('presence') == 'absent'):
                absent_roles[ev_id] = (entry['assigned_role'], _text(entry.get('project')))
    row_counts = {}
    for row in rows:
        row_id = _text(row.get('id'))
        if row_id:
            row_counts[row_id] = row_counts.get(row_id, 0) + 1
    holder_states = {}
    holder_counts = {}
    working = set()
    for evidence in _list(build.get('role_evidence')):
        holder = status._dict(status._dict(evidence).get('holder'))
        aid = holder.get('agent_id')
        hstate = holder.get('state')
        if (isinstance(aid, str) and aid
                and holder.get('presence') == 'connected'
                and holder.get('state_source') in ('orca', 'pod-orca')
                and isinstance(hstate, str)):
            if hstate in ('working', 'finishing'):
                working.add(aid)
            if hstate in TAB_STATUS:
                holder_counts[aid] = holder_counts.get(aid, 0) + 1
                holder_states[aid] = hstate
    for row in rows:
        ident, path = _text(row.get('id')), _text(row.get('path'))
        concierge = ident == 'role:concierge'
        record = 'concierge' if concierge else ident.rsplit('/', 1)[-1] if ident.startswith('role:') else None
        # The source's `who` names a Pod worktree, not the Run's coordinator tab: without that identity every Orca tab
        # is a generic worker of its worktree's task, none another's parent.
        role = record if concierge or record in ROLE_RANK else 'helper'
        # The direct receipt identifies the seat. Run and task evidence still govern the tree links.
        assigned = row.get('assigned_role')
        observed_role = row.get('_observed_tab_role') if agent_map and not build.get('stale') else ''
        if observed_role in ('analyst', 'designer', 'coordinator') and assigned in (None, 'worker', 'helper', 'scout'):
            assigned = observed_role
        direct_task_title = ''
        if record is None and assigned == 'coordinator':
            field = 'agent_title' if row.get('_direct_coordinator') is True else 'direct_task_title'
            direct_task_title = _text(row.get(field))
            if direct_task_title:
                assigned = None
        analyst_worker = 'analyst_worker_status' in row
        if analyst_worker and build.get('stale'):
            continue
        if record is None and assigned in ('analyst', 'helper', 'challenger', 'coordinator', 'designer',
                                           'builder', 'implementer', 'reviewer', 'scout', 'tester', 'fixer', 'worker'):
            role = assigned
        tab = _text(row.get('tab')) if record is not None else _text(row.get('state'))
        worktree_backed = record is None and row.get('worktree_backed') is True
        state = ('' if worktree_backed else 'idle' if row.get('idle_reason') and not agent_map
                 else 'parked' if record is not None and row.get('state') == 'parked'
                 else 'gone' if tab == 'absent' else TAB_STATUS.get(tab, 'quiet'))
        if role == 'designer' and tab in _DESIGNER_ROSTER_STATES:
            state = tab if not build.get('stale') else 'quiet'
        if ((state == 'quiet' or agent_map and record is not None and state not in ('parked', 'gone'))
                and not worktree_backed and not analyst_worker and not concierge
                and holder_counts.get(ident) == 1
                and not (role == 'designer' and tab in _DESIGNER_ROSTER_STATES and build.get('stale'))):
            state = TAB_STATUS[holder_states[ident]]
        if analyst_worker:
            activity = row['analyst_worker_status']
            state = 'finished' if activity == 'finished' else TAB_STATUS.get(activity, 'unknown')
        if concierge:
            phase = row.get('state')
            state = phase if not build.get('stale') and phase in ('working', 'idle', 'waiting', 'parked') else 'unknown'
        parts = path.split('/')
        task = (parts[3] if len(parts) > 3 and parts[1] == 'worktrees' else
                'main checkout' if len(parts) > 2 and parts[1] == 'dev' else '') if parts[0] == '~' else ''
        model, effort, agent = _text(row.get('model')), _text(row.get('effort')), _text(row.get('agent'))
        stale_helper_route = build.get('stale') and bool(row.get('route_dispatch_id'))
        if stale_helper_route:
            model = effort = ''
        output = row.get('last_output_at')
        observed = row.get('output_observed_at')
        if not status._dated(observed):
            observed = as_of
        output_known = (not build.get('stale') and status._dated(output) and observed is not None
                        and output <= observed)
        output_ref = max(now, observed) if now is not None and observed is not None else observed
        activity = ({'status_source': 'orca', 'status_reason': ''}
                    if (role == 'analyst' and not worktree_backed) or 'analyst_parent' in row else {})
        if not concierge and (state == 'working' or (state == 'quiet' and ident in working)):
            if output_known and output_ref - output <= WORKING_OUTPUT_MAX_AGE:
                state = 'working'
            elif output_known or not agent_map or record is not None and tab not in ('working', 'finishing'):
                state, activity = _unproved_working(row, output_known)
        agent_norm = ce_agents.normalize(agent)
        from ce_work import projection as _om_proj
        raw_source = '' if stale_helper_route else _text(row.get('model_source'))
        observed_route = status._dict(row.get('_observed_tab_route'))
        if (not model and record is None and not build.get('stale') and not worktree_backed
                and not _roster_row_inactive(row) and observed_route.get('agent') == agent_norm):
            observed_model = _text(observed_route.get('model'))
            if observed_model and _om_proj.pool_of_agent_row(agent_norm, observed_model, 'Orca live tab'):
                model, effort = observed_model, _text(observed_route.get('effort'))
                raw_source = 'Orca live tab'
        _, eff_norm = _om_proj.split_model_effort(model, effort)
        pool_id = _om_proj.pool_of_agent_row(agent_norm, model, raw_source)
        tab_role = _tab_role(row) if record is None and not assigned else ''
        raw_display_label = _text(row.get('display_label'))
        display_label = (raw_display_label
                         if (raw_display_label and record is None and row.get('unparented') is True
                             and role == 'worker' and not model and raw_source == 'no launch record')
                         else '')
        base_row = {key: value for key, value in row.items()
                    if key not in ('worktree_backed', 'display_label', '_folder_seat', '_observed_tab_role',
                                   '_observed_live_pane',
                                   '_direct_coordinator', 'direct_task_title', 'seat_absence', '_observed_tab_route',
                                   'state_since', '_state_since_state')
                    and not (stale_helper_route and key in ('effective_route', 'route_dispatch_id', 'route_skips'))}
        if direct_task_title:
            base_row['direct_task_title'] = direct_task_title
        seat_absence = None
        if (fresh_absence and record in ('director', 'lead') and row_counts.get(ident) == 1
                and row.get('source') == 'role record' and row.get('state') == 'running'
                and not row.get('idle_reason') and tab == 'absent' and state == 'gone'
                and absent_roles.get(ident) == (record, _text(row.get('project')))):
            seat_absence = {
                'absent': True,
                'recorded_state': 'running',
                'observed_at': _iso(records_at),
                'fresh_until': _iso(records_at + status.MAX_AGE),
            }
        raw_run = _text(row.get('run'))
        from ce_roles_thin import RUN as _RUN_RE
        verified_run = raw_run if (record is None and role in ('analyst', 'coordinator') and not worktree_backed
                                   and _RUN_RE.fullmatch(raw_run)) else ''
        lab_seat = role in ('analyst', 'designer') and ident.startswith('orca-folder:')
        analyst_override = role == 'analyst' and bool(_text(row.get('analyst_state')))
        final_disp = _display_state(state, seat_absence=(seat_absence is not None), lab=lab_seat)
        verified_state_since = None
        if not build.get('stale') and final_disp is not None and not analyst_override:
            if activity.get('status_source') == 'reported':
                report = status._dict(row.get('reported_status'))
                report_at = report.get('at')
                if (report.get('state') == state
                        and _display_state(report.get('state'), lab=lab_seat) == final_disp
                        and _bounded_dated(report_at, upper=now if status._dated(now) else 10**11)
                        and report_at > 10**9):
                    verified_state_since = _iso(report_at)
            elif (activity.get('status_source') != 'output-age'
                  and not concierge
                  and not worktree_backed
                  and not analyst_worker
                  and not row.get('idle_reason')
                  and not (record is not None and row.get('state') == 'parked')
                  and tab != 'absent'
                  and not (role == 'designer' and tab in ('resting', 'prompt'))):
                candidate_since = _valid_state_since(row.get('state_since'), now=now)
                bound_state = row.get('_state_since_state')
                tab_disp = _display_state(tab, lab=lab_seat)
                holder_working = (
                    record is not None
                    and row_counts.get(ident) == 1
                    and tab == 'unknown'
                    and ident in working
                    and state == 'working'
                    and final_disp == 'working'
                )
                if (candidate_since is not None
                        and (tab_disp == final_disp or holder_working)
                        and (bound_state is None or bound_state == final_disp)):
                    verified_state_since = candidate_since
        nodes.append(dict(base_row, node=ident, role=role,
                          agent=agent_norm if agent_norm in ce_agents.DISPLAY_AGENTS else 'unknown',
                          kind=agent_norm if agent_norm in ce_agents.DISPLAY_AGENTS else 'unknown',
                          pool=pool_id,
                          variant='', role_label=_text(row.get('who')) if record is not None else role,
                          kind_source=_text(row.get('source')) if agent_norm in ce_agents.DISPLAY_AGENTS else '',
                          branch='', issue=_text(row.get('issue')), issue_url=_text(row.get('issue_url')),
                          issue_title=_text(row.get('issue_title')), last_active=_iso(output) if output_known else '', path=path, task_status='',
                          model=model, effort=eff_norm or effort, model_short=_model_chip(model, eff_norm or effort),
                          model_source=((_text(row.get('source')) if concierge else raw_source or 'role record') if model
                                        else (raw_source if raw_source in ('no launch observed', 'no launch record', FOLDER_RESUMED_SOURCE) else '')),
                          title='' if direct_task_title else _text(row.get('who' if record is not None else 'agent_title')),
                          project=_text(row.get('project')), task=task, handle=_text(row.get('handle')), handle_short='',
                          run=verified_run,
                          status=state, last_output_minutes=int((output_ref - output) // 60) if output_known else None, worktree_status='',
                          connected='yes' if tab not in ('', 'absent') else 'no' if tab == 'absent' else '',
                          as_of=_text(build.get('records_at')), group=_text(row.get('group')) or path or _text(row.get('where')),
                          group_task=_text(row.get('group_task')) or task or _text(row.get('where')),
                          tab_role=tab_role, **({'display_label': display_label} if display_label else {}),
                          **({'seat_absence': seat_absence} if seat_absence is not None else {}),
                          **({'state_since': verified_state_since} if verified_state_since is not None else {}),
                          **activity))
    top = next((n for n in nodes if n['role'] == 'director'), None)
    analysts = {n['node'] for n in nodes if n['role'] == 'analyst'}
    leads = {}
    for n in nodes:
        if n['role'] == 'lead':
            leads.setdefault(n['project'], n)
    coordinators = {}
    for n in nodes:
        if n['role'] == 'coordinator':
            coordinators.setdefault(n['group'], n)
    omitted = set()
    for n in nodes:
        lead = leads.get(n['project'])
        if n['role'] in ('director', 'concierge'):
            n.update(parent='', lead='', group='', group_task='')
            continue
        if n['role'] == 'lead':
            n.update(parent=top['node'] if top else '', lead='', group='', group_task='')
            continue
        if n['role'] == 'analyst':
            parent = n.pop('analyst_parent', None)
            root = lead if n.get('dispatcher_role') == 'lead' else top
            matched = parent if root and root['node'] == parent else ''
            n.update(parent=matched, lead=matched if root is lead else '')
            continue
        if n['role'] in ('helper', 'challenger', 'worker', 'designer', 'scout') and 'analyst_parent' in n:
            parent = n.pop('analyst_parent')
            if (parent not in analysts and n.get('source') == 'Orca terminal inventory'
                    and n.get('connected') == 'yes' and n.get('handle') and not _roster_row_inactive(n)):
                n.update(parent='', lead='', parent_unknown=True)
            elif parent not in analysts:
                omitted.add(id(n))
            else:
                n.update(parent=parent, lead='')
            continue
        if n.get('unparented') is True:
            n.update(parent='', lead='')
            continue
        if agent_map and n['role'] == 'designer' and not n.get('assigned_role'):
            n.update(parent='', lead='', parent_unknown=True)
            continue
        owner = coordinators.get(n['group']) if n['role'] != 'coordinator' else None
        n.update(parent=(owner or lead or top or {}).get('node', ''), lead=lead['node'] if lead else '')
    kids = {}
    nodes = [n for n in nodes if id(n) not in omitted]
    for n in nodes:
        kids.setdefault(n['parent'], []).append(n)
    for group in kids.values():
        group.sort(key=lambda n: (ROLE_RANK.get(n['role'], 9), n['project'], n['task'], n['title'], n['node']))
    out, seen = [], set()

    def walk(n, depth):
        if n['node'] in seen:
            return
        seen.add(n['node'])
        n.update(depth=depth, order=len(out))
        out.append(n)
        for child in kids.get(n['node'], []):
            walk(child, depth + 1)
    for n in kids.get('', []) + nodes:
        walk(n, 0)
    for n in out:
        if title := n.get('direct_task_title'):
            n.pop('tab_title', None)
            n.update(role='coordinator', role_label='coordinator', title=title)
    return out


def _model_chip(model, effort):
    """Short model+effort chip (delegates to unified ce_work.projection.model_chip, FB-19)."""
    from ce_work.projection import model_chip
    return model_chip(model, effort)


def page_reply(view, *, headroom=0):
    """The page conversion on the existing owner read socket, bounded like the native view."""
    out = page(view)
    out['settled'] = [s for s in out['steps'] if s['status'] != 'open']
    out['steps'] = [s for s in out['steps'] if s['status'] == 'open']
    build = out['build'][0]
    budget = REPLY_BYTES
    if headroom:
        budget -= headroom + _bound_step_growth(out, _bound_step_ids(build)) + _release_history_growth(build)
    timeline = build.pop('timeline', None)
    catalog = build.pop('release_rows', None)
    pod_waits = build.pop('pod_waits', None)
    kpi_sparks = build.pop('kpi_sparks', None)
    stage_medians = build.pop('stage_medians_7d', None)
    since_events = build.pop('since_events', None)
    needs = build.get('needs_you')
    needs_posts = None
    telegram_until = build.pop('telegram_until', None)
    if needs is not None:
        needs_posts = needs.get('posts') if isinstance(needs.get('posts'), list) and needs['posts'] else None
        # Reserve the coverage and omission counts before fitting the existing rows and history.
        build['needs_you'] = {
            k: v for k, v in dict(needs, cards=[], omitted_cards=needs['omitted_cards'] + len(needs['cards'])).items()
            if k != 'posts'
        }
        telegram_url = build['needs_you'].pop('telegram_url', None)
    if isinstance(pod_waits, dict):
        build['pod_waits'] = _unavailable_pod_waits()
    has_waits = isinstance(pod_waits, dict) and pod_waits.get('status') == 'ok'
    gaps = list(build.get('gaps') or [])
    # page() appends reading-gap notices after work; reserve them before trimming any rows.
    notices = out['work'][-len(gaps):] if gaps else []
    if gaps:
        del out['work'][-len(gaps):]
    out['notices'] = notices
    # Reserve the omission notices before fitting. The compact observations stay in the base reply.
    catalog_gap = 'Release catalog: rows omitted to fit the reply'
    timeline_gap = 'Timelines: entries omitted to fit the reply'
    cards_gap = 'Owner cards: cards omitted to fit the reply'
    link_gap = 'Owner cards: link omitted to fit the reply'
    waits_gap = POD_WAITS_OMITTED_GAP
    provisional = []
    if catalog:
        provisional.append(catalog_gap)
    if timeline and any(timeline.get(key) for key in ('work', 'omitted_rows', 'omitted_events')):
        provisional.append(timeline_gap)
    if needs and needs['cards']:
        provisional.append(cards_gap)
        if telegram_url is not None:
            provisional.append(link_gap)
    if has_waits and pod_waits['items']:
        provisional.append(waits_gap)
    gaps.extend(provisional)
    build['gaps'] = gaps

    # Leave both large sections a share of the reply under pressure. Anything smaller only needs its actual size.
    share = REPLY_BYTES // 8
    catalog_reserve = _page_extra_size(_page_catalog(catalog, share)) if catalog is not None else 0
    timeline_reserve = _page_extra_size(_page_timeline(out, timeline, share)) if timeline is not None else 0
    cards_reserve = _page_extra_size(needs) - _page_extra_size(build['needs_you']) if needs else 0
    waits_reserve = (min(share, _page_extra_size(pod_waits) - _page_extra_size(build['pod_waits']))
                     if has_waits and pod_waits['items'] else 0)
    limit = budget - catalog_reserve - timeline_reserve - cards_reserve - waits_reserve

    names = ('role evidence rows', 'folded role operations', 'work', 'agents', 'settled')
    if 'release_history' in build:
        _fit_release_history(out, build['release_history'], limit)
    old_done = _trim_older_done(out, limit)

    def note(cut):
        counts = {name: cut.get(name, 0) for name in names}
        counts['work'] += old_done
        omitted = ['Board page: ' + str(n) + ' ' + name + ' omitted to fit the reply'
                   for name, n in counts.items() if n]
        build['gaps'] = gaps + omitted
        added = _page_work([], {'gaps': omitted})
        for index, row in enumerate(added):
            row['id'] = 'page-gap:' + str(index)
        out['notices'] = notices + added
    if old_done:
        note({})
    # Trim settled work oldest first, leaving the relative order of surviving rows intact.
    if _wire(out) > budget:
        positions = {id(row): index for index, row in enumerate(out['work'])}
        out['work'].sort(key=lambda row: (not row['id'].startswith(FOLLOW_UP_ROW_PREFIX),
                                         row['stage'] == 'done', -(_seconds(row.get('closed_at')) or 0)))
    else:
        positions = None
    _fit(out, names, note, limit=budget,
         nested={'role evidence rows': _list(build.get('role_evidence')),
                 'folded role operations': _list(build.get('folded_operations'))})
    if positions is not None:
        out['work'].sort(key=lambda row: positions[id(row)])
    out['work'] += out.pop('notices')
    out['steps'] += out.pop('settled')
    # Only retained work can contribute timeline entries. Fit current cards ahead of release history.
    timeline_reserve = _page_extra_size(_page_timeline(out, timeline, share)) if timeline is not None else 0
    omitted = set()
    if needs is not None:
        kept = build['needs_you']
        work_ids = {row['id'] for row in out['work']}
        # Provisional notices can trade space with optional rows. Do not discard a card
        # merely because the notices for other parts might be needed.
        notice_size = sum(len(json.dumps(gap)) + 2 for gap in provisional)
        card_limit = min(budget, budget - timeline_reserve + notice_size)
        for card in needs['cards']:
            kept['cards'].append(dict(card, work_id=card['work_id'] if card['work_id'] in work_ids else None))
            if _wire(out) > card_limit:
                kept['cards'].pop()
                omitted.add(cards_gap)
            else:
                kept['omitted_cards'] -= 1
        if kept['cards'] and telegram_url is not None:
            kept['telegram_url'] = telegram_url
            if telegram_until is not None:
                build['telegram_until'] = telegram_until
            if _wire(out) > card_limit:
                del kept['telegram_url']
                build.pop('telegram_until', None)
                omitted.add(link_gap)
    if has_waits:
        notice_size = sum(len(json.dumps(gap)) + 2 for gap in provisional if gap not in omitted)
        waits_limit = min(budget, budget - timeline_reserve + notice_size)
        build['pod_waits'] = pod_waits
        if _wire(out) > waits_limit:
            build['pod_waits'] = _unavailable_pod_waits()
            omitted.add(waits_gap)
    if timeline is not None:
        remaining = budget - _wire(out)
        catalog_share = min(catalog_reserve, max(0, remaining - timeline_reserve, remaining // 2))
        fields = _page_timeline(out, timeline, remaining - catalog_share)
        build.update(fields)
        if not fields or any(fields['timeline'][key] > timeline[key] for key in ('omitted_rows', 'omitted_events')):
            omitted.add(timeline_gap)
    if catalog is not None:
        fields = _page_catalog(catalog, budget - _wire(out))
        build.update(fields)
        if catalog and (not fields or fields['release_rows_omitted']):
            omitted.add(catalog_gap)
    build['gaps'] = [gap for gap in build['gaps'] if gap not in provisional or gap in omitted]
    if kpi_sparks is not None:
        build['kpi_sparks'] = kpi_sparks
        if _wire(out) > budget:
            build.pop('kpi_sparks', None)
    if stage_medians is not None:
        build['stage_medians_7d'] = stage_medians
        if _wire(out) > budget:
            build.pop('stage_medians_7d', None)
    if since_events is not None:
        build['since_events'] = since_events
        if _wire(out) > budget:
            build.pop('since_events', None)
    if needs_posts and isinstance(build.get('needs_you'), dict):
        build['needs_you']['posts'] = needs_posts
        if _wire(out) > budget:
            build['needs_you'].pop('posts', None)
    return out


def _trim_older_done(out, limit):
    """Make room for historical sections without sacrificing the newest page of Done work."""
    excess = _wire(out) - limit
    if excess <= 0:
        return 0
    work = out['work']
    newest = sorted((i for i, row in enumerate(work) if row['stage'] == 'done'),
                    key=lambda i: _seconds(work[i].get('closed_at')) or 0, reverse=True)
    dropped = set()
    for i in reversed(newest[PAGE_DONE_KEEP:]):
        dropped.add(i)
        excess -= len(json.dumps(work[i])) + 2
        if excess <= 0:
            break
    if dropped:
        out['work'] = [row for i, row in enumerate(work) if i not in dropped]
    return len(dropped)


def _page_extra_size(fields):
    # Adding these fields to a nonempty build row replaces braces with a comma and space.
    return len(json.dumps(fields)) if fields else 0


def _is_current_tool_row(row):
    return isinstance(row, dict) and row.get('dev') == 'now' and row.get('product') in ('Pod', 'Orca')


def _page_catalog(rows, room):
    """Fit whole release rows, newest first, preserving current Pod/Orca rows when truncating."""
    remaining = room - _page_extra_size({'release_rows': [], 'release_rows_omitted': len(rows)})
    if remaining < 0:
        return {}
    selected = []
    for row in rows:
        size = len(json.dumps(row)) + (2 if selected else 0)
        if size > remaining:
            break
        selected.append(row)
        remaining -= size
    if len(selected) < len(rows):
        for row in rows[len(selected):]:
            if not _is_current_tool_row(row):
                continue
            trial = list(selected)
            trial_remaining = remaining
            need = len(json.dumps(row)) + (2 if trial else 0)
            while need > trial_remaining and trial:
                drop_idx = next(
                    (i for i in range(len(trial) - 1, -1, -1) if not _is_current_tool_row(trial[i])),
                    None,
                )
                if drop_idx is None:
                    break
                dropped = trial.pop(drop_idx)
                trial_remaining += len(json.dumps(dropped)) + (2 if trial else 0)
                need = len(json.dumps(row)) + (2 if trial else 0)
            if need <= trial_remaining:
                trial.append(row)
                selected = trial
                remaining = trial_remaining - need
    return {'release_rows': selected, 'release_rows_omitted': len(rows) - len(selected)}


def _page_timeline(out, timeline, room):
    """Fit whole timeline entries for retained work rows."""
    fitted = dict(timeline, work={})
    fitted.pop('steps', None)
    work_tl = status._dict(timeline.get('work'))
    fitted['omitted_rows'] += len(work_tl)
    fitted['omitted_events'] += sum(len(entry['events']) + entry['omitted_events']
                                    for entry in work_tl.values())
    fields = {'timeline': fitted}
    used = _page_extra_size(fields)
    if used > room:
        counts = {'timeline': {key: fitted[key] for key in ('omitted_rows', 'omitted_events')}}
        return counts if _page_extra_size(counts) <= room else {}
    entries = fitted['work']
    for row in out['work']:
        ident = row['id']
        entry = work_tl.get(ident)
        if entry is None or ident in entries:
            continue
        size = len(json.dumps(ident)) + len(json.dumps(entry)) + (4 if entries else 2)
        # Omission counts only shrink as entries are restored.
        if used + size > room:
            continue
        entries[ident] = entry
        used += size
        fitted['omitted_rows'] -= 1
        fitted['omitted_events'] -= len(entry['events']) + entry['omitted_events']
    return fields


def _step_dev_release(history, *, stale):
    if not stale:
        try:
            current = status._dict(status._dict(history).get('current'))
            fact = _release_evidence(current.get('dev'), 'dev')
            if fact['state'] == 'verified':
                return fact['version'], fact['commit']
        except Exception:
            pass
    return '', None


def step_dev_version(history, *, stale):
    return _step_dev_release(history, stale=stale)[0]


_STEP_WAIT = re.compile(
    r'\b(?:only after|(?:run|paste|do) (?:it|this|them) (?:once|after|when)) ((?:[^.;\r\n]|(?<=\d)\.(?=\d))+)', re.I)
_STEP_RELEASE = re.compile(
    r'(?:(?:OS(?: release)?|dev release|release) )?v?([0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4})'
    r'(?: (?:is installed(?: on dev)?|is on dev|lands on dev|ships to dev))?', re.I)
BOUND_RELEASE_BLOCKER = 'Waiting for the bound OS release on dev'


def _bound_step_ids(build):
    links = status._dict(status._dict(build).get('release_steps'))
    return {ident for ids in links.values() for ident in _list(ids) if isinstance(ident, str)}


def _ready_bound_steps(section, bound_ids):
    for step in _list(status._dict(section).get('steps')):
        if (isinstance(step, dict) and step.get('status') == 'open' and step.get('blocker') == ''
                and isinstance(step.get('id'), str) and step['id'] in bound_ids):
            yield step


def _bound_step_growth(section, bound_ids):
    return sum(1 for _ in _ready_bound_steps(section, bound_ids)) * (len(json.dumps(BOUND_RELEASE_BLOCKER)) - 2)


def _step_version(value):
    return tuple(map(int, value.split('.'))) if re.fullmatch(r'[0-9]{1,4}(?:\.[0-9]{1,4}){2}', _text(value)) else ()


def step_blocker(step, dev_version, *, dev_commit=None):
    """Check a Step's release binding and retained prerequisites against verified dev evidence."""
    fallback = 'Waiting for a recorded prerequisite'
    if step.get('status') != 'open':
        return ''
    try:
        if re.search(r'after[- ](the[- ])?reboot', _text(step.get('id')) + ' ' + _text(step.get('title')), re.I):
            return 'Waiting for the reboot'
        needed = ()
        for prose in (_text(step.get('note')), _text(step.get('why'))):
            prose = re.sub(r'step \d+ \(([^)]+)\)', r'\1', prose)
            for condition in _STEP_WAIT.finditer(prose):
                release = _STEP_RELEASE.fullmatch(condition[1].strip())
                if not release:
                    return fallback
                needed = max(needed, _step_version(release[1]))
        bound = step.get('release')
        if bound and dev_commit != bound:
            return BOUND_RELEASE_BLOCKER
        if needed and _step_version(dev_version) < needed:
            return 'Waiting for OS ' + '.'.join(map(str, needed)) + ' on dev'
    except Exception:
        return fallback
    return ''


def _page_step(step, dev_version='', *, dev_commit=None):
    """A step in the page's step-file fields only: the page lists a step with any other non-empty field as rejected.
    j3w1's done or drop note is its notes; readiness uses the shared blocker decision."""
    if not isinstance(step, dict) or not set(step) <= (STORED_STEP_ALLOWED | {'source'}):
        raise Refused('A step row contains an unsupported field. Nothing was recorded.')
    step_status = _text(step.get('status'))
    created, updated, closed = _text(step.get('created')), _text(step.get('updated')), _text(step.get('closed'))
    if (step_status not in STORED_STEP_STATUSES
            or _step_timestamp(created) is None
            or (updated and _step_timestamp(updated) is None)
            or (step_status == 'open' and closed != '')
            or (step_status != 'open' and _step_timestamp(closed) is None)):
        raise Refused('A step row contains an invalid lifecycle timestamp. Nothing was recorded.')
    parts = step_parts.validate_parts(step.get('parts'))
    row = {'id': _text(step.get('id')), 'title': _text(step.get('title')), 'why': _text(step.get('why')),
           'parts': parts, 'from': _text(step.get('from')), 'created': created,
           'status': step_status, 'order': 0, 'notes': _text(step.get('note')),
           'blocker': step_blocker(step, dev_version, dev_commit=dev_commit),
           '_updated': closed or updated or created}
    return {key: row[key] for key in PAGE_STEP}


def _page_build(build, work, agents, steps):
    """`at` is when OS read the records (the page marks it amber after two hours); OS's own fields stay."""
    display = {key: value for key, value in build.items() if key != 'at'}
    if 'folded_operations' in display:
        display['folded_operations'] = _list(display['folded_operations']).copy()
    if 'role_evidence' in display:
        activity = {row['node']: row for row in agents if row.get('status_source') in ('reported', 'output-age')}
        evidence = []
        for row in _list(display['role_evidence']):
            holder = status._dict(status._dict(row).get('holder'))
            shown = activity.get(holder.get('agent_id'))
            if shown and holder.get('state') in ('working', 'finishing'):
                row = dict(row, holder=dict(holder, state=shown['status'], state_source=shown['status_source'],
                                            state_reason=shown['status_reason']))
            evidence.append(row)
        display['role_evidence'] = evidence
    if 'release_history' in display:
        display['release_history'] = deepcopy(display['release_history'])
    if isinstance(display.get('pod_waits'), dict):
        display['pod_waits'] = dict(display['pod_waits'], items=list(_list(display['pod_waits'].get('items'))))
    release_steps = {}
    for step in [row for row in steps if row.get('status') == 'open'][:OPEN_STEPS]:
        ident, release = _text(step.get('id')), status._hex(step.get('release'), 40)
        if release and STEP_ID.fullmatch(ident):
            release_steps.setdefault(release, []).append(ident)
    if release_steps:
        display['release_steps'] = release_steps
    if build.get('schema') == SCHEMA:
        display['roles'] = role_catalogue()
    return dict(display, built_at=_text(build.get('at')),
                id='build', at=_text(build.get('records_at')), by='OS', work_rows=len(work), agents=len(agents))


# ---------- the command line, as j3w1 or an Orca agent; never root ----------

def exchange(path, request, timeout=30):
    from ce_telegram_relay import exchange as send
    return send(path, request, timeout=timeout)


def _as_root():
    return os.geteuid() == 0


def _owner_admin():
    import types
    return types.SimpleNamespace(store=st.Store())


def _write_request(request):
    """With sudo: j3w1's own write in process, after the owner principal. Without: the Director's, over the socket."""
    if not _as_root():
        return _ask(request)
    try:
        return owner_change(_owner_admin(), request, now=time.time())
    except (Refused, OSError, st.StoreError) as error:
        return {'ok': False, 'error': 'refused', 'message': str(error)[:300]}


def _ask(request):
    from ce_owner_requests import SOCKET
    try:
        return exchange(SOCKET, request, timeout=30)
    except (OSError, ValueError) as error:
        return {'ok': False, 'error': 'board_unavailable',
                'message': type(error).__name__ + ': OS did not answer; nothing is known to have changed. Retry.'}


def _write(folder, datasets):
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        raise Refused(str(folder) + ' must be a folder of this account; nothing was written.')
    os.chmod(folder, 0o700)
    upload = []
    for name, rows in datasets:
        body = (json.dumps({'rows': rows}, ensure_ascii=False, indent=0) + '\n').encode()
        path = folder / (name + '.json')
        st.write_atomic(path, body)
        upload.append({'dataset': name, 'file': str(path), 'rows': len(rows), 'bytes': len(body)})
    return upload


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(prog='omctl tasks board')
    parts = parser.add_subparsers(dest='part', required=True)
    build = parts.add_parser('build')
    build.add_argument('--details', action='store_true')
    build.add_argument('--json', action='store_true')
    steps = parts.add_parser('step').add_subparsers(dest='action', required=True)
    add = steps.add_parser('add')
    for flag in ('--id', '--title', '--why'):
        add.add_argument(flag, required=True)
    step_parts.add_part_arguments(add)
    add.add_argument('--expect')
    add.add_argument('--from', dest='source')
    add.add_argument('--release')
    add.add_argument('--json', action='store_true')
    for verb in ('done', 'drop'):
        settle = steps.add_parser(verb)
        settle.add_argument('id')
        settle.add_argument('--note')
        settle.add_argument('--json', action='store_true')
    steps.add_parser('list').add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    sender = {'handle': os.environ.get('ORCA_TERMINAL_HANDLE'), 'pane': os.environ.get('ORCA_PANE_KEY')}
    if args.part == 'build':
        return _build(args)
    if args.part == 'step' and args.action == 'list':
        reply = _ask({'v': 1, 'op': 'board.read'})
        reply = {'ok': True, 'steps': reply['board']['steps']} if reply.get('ok') is True else reply
        return _print(args, reply, lambda: '\n'.join(_step_text(step) for step in reply['steps']) or 'No steps for j3w1.')
    if args.part == 'step' and args.action == 'add':
        if not args.parts:
            parser.error('add at least one part with --instruction, --command or --prompt')
        try:
            validated = step_parts.validate_parts(
                args.parts,
                count_message='A step needs 1 to ' + str(PARTS) + ' typed parts (instruction, command or prompt). '
                              'Nothing was recorded.',
            )
        except Refused as error:
            parser.error(str(error))
        step = {'id': args.id, 'title': args.title, 'why': args.why, 'parts': validated}
        step.update({k: v for k, v in (('expect', args.expect), ('from', args.source), ('release', args.release))
                     if v is not None})
        request = {'v': 1, 'op': 'board.step', 'action': 'add', 'sender': sender, 'step': step}
    else:
        request = {'v': 1, 'op': 'board.step', 'action': args.action, 'sender': sender, 'id': args.id}
        request.update({'note': args.note} if args.note is not None else {})
    reply = _write_request(request)
    return _print(args, reply, lambda: 'Board ' + str(reply.get('change')) + ': '
                  + str((reply.get('step') or {}).get('id') or args.id))


def _step_text(step):
    lines = [step.get('status', '') + ' · ' + step.get('id', '') + ' · ' + step.get('title', '')]
    for number, part in enumerate(step.get('parts') or [], 1):
        kind = part.get('kind', '')
        body = str(part.get('text', '')).replace('\n', '\n     ')
        if kind == 'command':
            label = '[command · ' + str(part.get('where', '')) + '] '
        elif kind == 'prompt':
            label = '[prompt · ' + str(part.get('to', '')) + '] '
        else:
            label = '[' + (kind or 'instruction') + '] '
        lines.append('  ' + str(number) + '. ' + label + body)
    return '\n'.join(lines)


def _print(args, reply, text):
    if args.json:
        print(json.dumps(reply, ensure_ascii=False))
    elif reply.get('ok') is True:
        print(text())
    else:
        print(str(reply.get('message') or reply.get('error') or 'Board request refused.'), file=sys.stderr)
    return 0 if reply.get('ok') is True else 3


def _build(args):
    reply = _ask({'v': 1, 'op': 'board.read'})
    if reply.get('ok') is True and args.details:
        details = _ask({'v': 1, 'op': 'board.read', 'part': 'details'})
        reply = details if details.get('ok') is not True else dict(reply, details=details['board']['details'])
    if reply.get('ok') is True:
        try:
            found = page(reply['board'])      # the local page's own fields
            # Details keep OS's rows and carry the page's long-text fields empty: OS reads no About, Why,
            # Solves or Done when lines.
            datasets = _write(FOLDER, [(name, found[name]) for name in DATASETS]
                            + ([('details', [dict(row, **dict.fromkeys(DETAIL_FIELDS, '')) for row in reply['details']])]
                               if args.details else []))
            if not args.details:
                (FOLDER / 'details.json').unlink(missing_ok=True)
        except (OSError, Refused) as error:
            reply = {'ok': False, 'error': 'board_unwritten', 'message': str(error)[:300]}
        except (KeyError, TypeError, ValueError, AttributeError, IndexError) as error:
            reply = {'ok': False, 'error': 'board_unmapped',
                     'message': type(error).__name__ + ': the board view could not be put in the page\'s fields; '
                                'nothing was written.'}
        else:
            build = (reply['board'].get('build') or [{}])[0]
            reply = {'ok': True, 'folder': str(FOLDER), 'datasets': datasets, 'records_at': build.get('records_at'),
                     'stale': build.get('stale'), 'gaps': build.get('gaps'),
                     'next': 'These files are local diagnostics. The live Workboard refuses agents with 403: report it and stop.'}
    return _print(args, reply, lambda: '\n'.join(
        ['Board datasets in ' + reply['folder'] + (' (records STALE)' if reply['stale'] else '') + ':']
        + ['  ' + u['dataset'] + ': ' + str(u['rows']) + ' rows, ' + u['file'] for u in reply['datasets']]
        + ['  Gap: ' + g for g in reply['gaps'] or []] + [reply['next']]))
