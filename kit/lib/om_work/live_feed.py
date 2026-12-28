"""Live real-time communication tailer & bounded NDJSON ring for /om Agents tab (Wave 3 B6).

Watches Orca's orchestration.db-wal via kernel inotify (75ms debounce, 0% idle CPU), reads
only indexed read-only metadata (`mode=ro`, `PRAGMA query_only=ON`, NEVER raw `body`),
resolves handles to full node descriptors (`id`, `role`, `label`, `agent`, `model`, `effort`,
`pool`, `parent_id`), scrubs subjects to <=140 chars via `om_redact`, and appends to
`/run/om-admin/om/comms.ndjson` (`root:j3w1 0640`, bounded ring of 100 events).

It also publishes the live roster, `/run/om-admin/om/roster.json`: the Orca dispatches that are still running
(not settled), each with its real creator, so the Agent Map shows only live agents and hangs each from its parent.
"""
from __future__ import annotations

import asyncio
import collections
import ctypes
import ctypes.util
import datetime as dt
import errno
import hashlib
import json
import os
import pathlib
import pwd
import re
import sqlite3
import stat
import struct
import sys
import threading
import time
from urllib.parse import quote as _uri_quote

import om_agents
import om_core as c
from om_work import projection as proj
from om_work import wake
from om_orca_names import lead_label
import om_redact

COMMS_PATH = proj.PUBLISH_DIR / 'comms.ndjson'
ROSTER_PATH = proj.PUBLISH_DIR / 'roster.json'
ROSTER_MAX = wake.ROSTER_MAX
LIVE_METADATA_CAP = 256
LIVE_METADATA_OP_BUDGET = 100_000
LIVE_METADATA_PROGRESS_STEP = 1_000
ORCA_DB_PATH = c.HOME / '.config/orca/orchestration.db'
RING_MAX = 100
RING_TRIM_AT = 150
COMMS_MAX_BYTES = 2 * 1024 * 1024
PENDING_RING_MAX = 512
ROSTER_HOLD_MAX_S = 2.0
SUMMARY_MAX = 140
DEBOUNCE_S = 0.075
FALLBACK_POLL_S = 2.0

KINDS = (
    'command', 'dispatch', 'status', 'done',
    'review_pass', 'review_fail', 'question', 'escalation', 'owner_reply',
)

# Linux inotify constants (x86_64 / aarch64)
IN_MODIFY = wake.IN_MODIFY
IN_CLOSE_WRITE = wake.IN_CLOSE_WRITE
IN_MOVED_FROM = wake.IN_MOVED_FROM
IN_MOVED_TO = wake.IN_MOVED_TO
IN_CREATE = wake.IN_CREATE
IN_DELETE = wake.IN_DELETE
IN_DELETE_SELF = wake.IN_DELETE_SELF
IN_MOVE_SELF = wake.IN_MOVE_SELF
IN_Q_OVERFLOW = wake.IN_Q_OVERFLOW
IN_IGNORED = wake.IN_IGNORED
IN_ISDIR = wake.IN_ISDIR
IN_NONBLOCK = wake.IN_NONBLOCK
IN_CLOEXEC = wake.IN_CLOEXEC
_INOTIFY_HEADER = struct.Struct('iIII')

_PASS_RE = re.compile(r'\bPASS\b|\bapproved\b', re.I)
_FAIL_RE = re.compile(r'\b(?:FAIL|CHANGES(?:_REQUESTED)?|REJECTED|BLOCKED)\b', re.I)
_CTRL_WS = re.compile(r'[\x00-\x1f\x7f\s]+')


def scrub_subject(text: str | None, limit: int = SUMMARY_MAX) -> str:
    """Scrub secrets and collapse whitespace; strictly <=140 chars, never raw bodies."""
    if not text:
        return ''
    clean, _ = om_redact.sanitize(str(text))
    flat = _CTRL_WS.sub(' ', clean).strip()
    if len(flat) > limit:
        return flat[:limit - 1].rstrip() + '…'
    return flat


def _iso_utc(raw: str | float | int | None = None) -> str:
    if isinstance(raw, (int, float)):
        return dt.datetime.fromtimestamp(float(raw), dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    s = str(raw or '').strip()
    if s:
        if 'T' in s and (s.endswith('Z') or '+' in s):
            return s
        if len(s) == 19 and s[10] == ' ':
            return s.replace(' ', 'T') + 'Z'
        return s
    return dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def parse_ts_epoch(ts: str | None) -> float | None:
    if not ts:
        return None
    try:
        s = str(ts).strip()
        if s.endswith('Z'):
            s = s[:-1] + '+00:00'
        return dt.datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


def _parse_json(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if not raw or not isinstance(raw, str):
        return {}
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except ValueError:
        return {}


# Only role records identify standing roles. Task titles can identify dispatch roles.
_ROLE_WORDS = (
    ('analyst', re.compile(r'\banalyst')),
    ('challenger', re.compile(r'\bchalleng')),
    ('reviewer', re.compile(r'\breview')),
    ('scout', re.compile(r'\b(?:scout|investigat)')),
    ('designer', re.compile(r'design')),
    ('tester', re.compile(r'\btester\b')),
    ('builder', re.compile(r'\b(?:build\w*|implement\w*|fix\w*|remov\w*|ui-)')),
    ('coordinator', re.compile(r'\bcoord')),
)
_SPEC_ROLE = re.compile(r'(?m)^[ \t]*Role:[ \t]*([^\n]{1,120})')
_POD_TITLE_IDENTITY = re.compile(r'^\s*\[([^\s\[\]:]{1,128}):(a[1-9][0-9]*(?:\.[0-9]+)*)\]')
_POD_PACKET_HEADING = re.compile(
    r'^\ufeff?# Assignment ([^\s\[\]:]{1,128}) (a[1-9][0-9]*(?:\.[0-9]+)*) \((implement|review|investigate)\)[ \t]*(?:\r?\n|\Z)'
)
_POD_BOUNDARY_PROFILE = re.compile(
    r'^- Profile: ([A-Za-z0-9][A-Za-z0-9._-]{0,63})(?: \(mcp: (?:on|off)\))?$'
)
_POD_ROLE_MAP = {'implement': 'builder', 'review': 'reviewer', 'investigate': 'scout'}
SPEC_HEAD = 400
POD_SPEC_MAX = 65536
WORKER_LABEL_CHARS = 80


def spec_role(spec_head) -> str:
    """The `Role:` line a dispatcher wrote at the top of the task, the dispatch's own statement of its role."""
    found = _SPEC_ROLE.search(str(spec_head or '')[:SPEC_HEAD])
    return found[1] if found else ''


def parse_pod_packet(task_title, spec, *, spec_len: int | None = None) -> dict | None:
    """Validate Pod's generated packet contract (`[obj:aN]`, line-1 `# Assignment`, and authoritative `## Boundaries`).

    Returns `{'objective', 'assignment', 'role', 'profile'}` only when `task_title` and line 1 of `spec` agree on
    the exact `(objective, assignment)` identity. Extracts `- Profile:` strictly from the last generated `## Boundaries`
    section preceding Pod's generated `## Result` footer on a complete (non-truncated) packet, so user text mimicking
    headings or `Role:` lines can never spoof it.
    """
    if not isinstance(task_title, str) or not isinstance(spec, str):
        return None
    title_m = _POD_TITLE_IDENTITY.match(task_title)
    if not title_m:
        return None
    head_m = _POD_PACKET_HEADING.match(spec)
    if not head_m:
        return None
    if (head_m[1], head_m[2]) != (title_m[1], title_m[2]):
        return None
    profile = ''
    complete = spec_len is None or (isinstance(spec_len, int) and 0 <= spec_len <= POD_SPEC_MAX)
    if complete and len(spec) <= POD_SPEC_MAX:
        lines = spec.splitlines()
        r_idx = -1
        for i in range(len(lines) - 1, -1, -1):
            if (lines[i] == '## Result'
                    and i + 2 < len(lines)
                    and lines[i + 1] == ''
                    and lines[i + 2].startswith('Finish through Orca as its instructions say.')):
                r_idx = i
                break
        if r_idx > 0:
            b_idx = -1
            for i in range(r_idx - 1, -1, -1):
                if lines[i] == '## Boundaries':
                    b_idx = i
                    break
            if b_idx > 0 and not any(ln == '## Boundaries' for ln in lines[r_idx + 1:]):
                idx = b_idx + 1
                if idx < r_idx and lines[idx] == '':
                    idx += 1
                valid_tail = (
                    idx < r_idx
                    and lines[idx].startswith(('- Base commit: ', '- Folder: '))
                    and all(
                        (not ln.startswith('## ')) or ln in ('## Reviewer context', '## Prior reviewer notes')
                        for ln in lines[b_idx + 1:r_idx]
                    )
                )
                if valid_tail and idx + 1 < r_idx:
                    prof_m = _POD_BOUNDARY_PROFILE.match(lines[idx + 1])
                    if (prof_m and idx + 2 < r_idx
                            and lines[idx + 2].startswith((
                                '- Browser scope: ', '- Change only: ', '- Review ', '- Read only. Change nothing.',
                            ))):
                        profile = prof_m[1].lower()
    return {'objective': head_m[1], 'assignment': head_m[2], 'role': head_m[3], 'profile': profile}


def pod_packet_role(packet: dict) -> str:
    """Authoritative canonical role for a validated Pod packet (`implement` + `ui-design` -> `designer`)."""
    role_word = str(packet.get('role') or '')
    profile = str(packet.get('profile') or '').strip().lower()
    if role_word == 'implement' and profile == 'ui-design':
        return 'designer'
    return _POD_ROLE_MAP.get(role_word, 'worker')


def _infer_role(profile: str = '', title: str = '', fallback: str = 'worker', *, stated: str = '') -> str:
    for text in (stated, f'{profile} {title}'):
        low = str(text or '').lower()
        for role, words in _ROLE_WORDS:
            if words.search(low):
                return role
    return fallback


def _resolve_dispatch_identity(t_title, d_name, spec_text, spec_len, profile: str, ctx_id: str, *,
                               has_native_origin: bool, task_run_ok: bool) -> tuple[str, bool, bool, str, str]:
    """Return `(role, pod_owned, pod_dispatch, stated, title)` using Pod's contract for Pod and `_infer_role` for native."""
    pod_owned = is_pod_task_title(t_title)
    pod_packet = (
        parse_pod_packet(t_title, spec_text, spec_len=spec_len)
        if (pod_owned and not has_native_origin and task_run_ok)
        else None
    )
    title = str(d_name or t_title or profile or ctx_id)
    if pod_packet is not None:
        return pod_packet_role(pod_packet), pod_owned, True, '', title
    stated = spec_role(spec_text)
    role = _infer_role(profile, title, fallback='worker', stated=stated)
    return role, pod_owned, False, stated, title


def _launch_model_effort(agent: str, model: str, effort: str | None) -> tuple[str, str]:
    # Antigravity encodes effort in its model argument. Other providers can use the same suffixes in model IDs.
    if agent == 'antigravity':
        return proj.split_model_effort(model, effort)
    return str(model or '').strip(), str(effort or '').strip().lower()


def _owner_identity() -> tuple[str, str]:
    import om_settings
    snap = om_settings.core_snapshot()
    return str(snap['owner_name']), str(snap['linux_user'])


def _owner_aliases() -> frozenset[str]:
    owner_name, linux_user = _owner_identity()
    return frozenset({'owner', owner_name.lower(), linux_user.lower()} - {''})


def owner_node() -> dict:
    owner_name, _ = _owner_identity()
    return make_node('owner', role='owner', label=owner_name, parent_id='')


def _observed_terminal_handle(handle: str | None) -> str:
    """Return a concrete observed terminal handle, or '' for empty/unbound legacy aliases."""
    h = str(handle or '').strip()
    if not h or h.startswith(('run:', 'dispatch:')) or h.lower() in (_owner_aliases() | {'concierge', 'director'}):
        return ''
    return h


def _attach_observed_handle(node: dict, raw_handle: str | None) -> dict:
    """Record independently observed endpoint proof additively without mutating the descriptor's routing handle."""
    out = dict(node)
    out['observed_handle'] = _observed_terminal_handle(raw_handle)
    return out


def make_node(node_id: str, *, role: str = 'worker', label: str = '', agent: str = '',
              model: str = '', effort: str = '', pool: str = '', parent_id: str = 'director',
              handle: str = '') -> dict:
    norm_agent = om_agents.normalize(agent) if agent else ''
    if norm_agent not in om_agents.DISPLAY_AGENTS:
        norm_agent = str(agent or '').strip().lower()
    base_model, eff = _launch_model_effort(norm_agent, model, effort)
    # an Antigravity pool follows its model (agy-claude or agy-gemini): with no recorded model it is not known
    resolved_pool = str(pool or '').strip() or (
        proj.pool_of(norm_agent, model or base_model) if base_model or norm_agent != 'antigravity' else '')
    return {
        'id': str(node_id),
        'role': str(role or 'worker'),
        'label': str(label or node_id),
        'agent': norm_agent,
        'model': base_model,
        'effort': eff,
        'pool': resolved_pool,
        'parent_id': str(parent_id or ''),
        'handle': str(handle or ''),
    }


OWNER_NODE = owner_node()
CONCIERGE_NODE = make_node('concierge', role='concierge', label='OM Hermes', parent_id='owner')
SYSTEM_NODE = make_node('system', role='system', label='System', parent_id='director')


def classify_kind(raw_type: str, from_node: dict, to_node: dict, subject: str = '',
                  payload: dict | None = None, *, source: str = 'orca') -> str | None:
    """Map raw Orca/Pod/Telegram event into one of the 9 canonical kinds (None = filtered)."""
    rt = str(raw_type or '').strip().lower()
    if rt == 'heartbeat':
        return None
    meta = payload if isinstance(payload, dict) else {}
    outcome = str(meta.get('outcome') or '').strip().lower()
    verdict = str(meta.get('verdict') or '').strip().upper()
    from_role = str((from_node or {}).get('role') or '').lower()

    if rt == 'owner_reply' or from_role == 'owner':
        return 'owner_reply'
    if rt == 'review_pass':
        return 'review_pass'
    if rt == 'review_fail':
        return 'review_fail'
    if rt == 'worker_done':
        if outcome == 'failed':
            return 'escalation'
        is_reviewer = from_role == 'reviewer' or 'review' in str((from_node or {}).get('label') or '').lower()
        if verdict == 'PASS' or (is_reviewer and _PASS_RE.search(subject or '') and not _FAIL_RE.search(subject or '')):
            return 'review_pass'
        if verdict in ('FAIL', 'CHANGES', 'CHANGES_REQUESTED') or (is_reviewer and _FAIL_RE.search(subject or '')):
            return 'review_fail'
        return 'done'
    if rt == 'merge_ready':
        return 'done'
    if rt in ('escalation', 'quota_state'):
        return 'escalation'
    if rt in ('question', 'decision_gate'):
        return 'question'
    if source == 'orca_dispatch':
        return 'dispatch'
    if rt == 'command':
        return 'command'
    if from_role in ('director', 'concierge') and rt in ('handoff', 'dispatch', 'status'):
        return 'command'
    if rt == 'dispatch':
        return 'dispatch'
    return 'status'


def launch_route(start_options) -> tuple[str, str, str]:
    """`(agent, model, effort)` from Orca's worker start options: the effective launch route, else the requested one.

    A field Orca did not record stays empty: the map shows it as a gap, never a guess.
    """
    opts = _parse_json(start_options)
    launch = opts.get('launch') if isinstance(opts.get('launch'), dict) else {}
    for key in ('effective', 'requested'):
        route = launch.get(key)
        if isinstance(route, dict) and isinstance(route.get('agent'), str) and route['agent']:
            return (route['agent'], route['model'] if isinstance(route.get('model'), str) else '',
                    route['effort'] if isinstance(route.get('effort'), str) else '')
    return (opts['agent'] if isinstance(opts.get('agent'), str) else ''), '', ''


def _tables(conn: sqlite3.Connection) -> set[str]:
    try:
        return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    except sqlite3.Error:
        return set()


def _table_cols(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {str(r[1]) for r in conn.execute(f'PRAGMA table_info({table})').fetchall()
                if len(r) > 1 and isinstance(r[1], str)}
    except sqlite3.Error:
        return set()


def _spec_select_expr() -> str:
    return (
        "CASE WHEN t.task_title GLOB '*[[]*:a[1-9]*]*' "
        f'THEN substr(t.spec, 1, {POD_SPEC_MAX}) '
        f'ELSE substr(t.spec, 1, {SPEC_HEAD}) END, length(t.spec)'
    )


def _dispatch_sql(tables: set[str], where: str, *, dc_cols: set[str] | None = None,
                  task_cols: set[str] | None = None) -> str:
    """One dispatch row: context, worker, task title, bounded spec metadata, native origin, and dock model."""
    dock = 'worker_dock_facts' in tables
    origin_expr = 'd.origin_ref' if (dc_cols and 'origin_ref' in dc_cols) else 'NULL'
    task_run_expr = 't.run_id' if (task_cols is None or 'run_id' in task_cols) else 'NULL'
    return ('SELECT d.id, d.run_id, d.task_id, d.assignee_handle, d.creator_handle, '
            f'w.start_options, t.task_title, t.display_name, {_spec_select_expr()}, '
            + ('f.model, ' if dock else 'NULL, ')
            + f'{task_run_expr}, {origin_expr} '
            + 'FROM dispatch_contexts d '
            'LEFT JOIN worker_dispatches w ON w.dispatch_id = d.id '
            'LEFT JOIN tasks t ON t.id = d.task_id '
            + ('LEFT JOIN worker_dock_facts f ON f.dispatch_id = d.id ' if dock else '') + where)


def dispatch_route(opts: dict, dock_model) -> tuple[str, str, str, str]:
    """`(agent, model, effort, source)`: Orca's launch route, and where it recorded no model, the model its worker dock
    recorded for the same dispatch. The source names which one, in words."""
    agent, model, effort = launch_route(opts)
    if model:
        return agent, model, effort, 'Orca launch route'
    if isinstance(dock_model, str) and dock_model.strip() and agent:
        return agent, dock_model.strip(), effort, 'Orca worker dock'
    return agent, model, effort, 'Orca launch route' if agent else ''


def _canonical_abs_path(value) -> str:
    if not isinstance(value, str) or not value.startswith('/') or '\0' in value:
        return ''
    norm = os.path.normpath(value)
    if norm != value or value == '/':
        return ''
    if any(part in ('', '.', '..') for part in pathlib.PurePosixPath(value).parts[1:]):
        return ''
    return value


def dispatch_worktree(opts: dict, worktree_id: str | None = None) -> str:
    """The worktree path Orca assigned (`worktree_id` or `resolvedWorktreeId` `<id>::<path>`), else `path:/...`."""
    for candidate in (worktree_id, opts.get('resolvedWorktreeId')):
        if isinstance(candidate, str) and '::/' in candidate:
            path = _canonical_abs_path(candidate.split('::', 1)[1])
            if path:
                return path
    asked = opts.get('worktree')
    if isinstance(asked, str) and asked.startswith('path:/'):
        return _canonical_abs_path(asked[5:])
    return ''


class NodeResolver:
    """Resolves Orca handles (`term_*`, `run:*`, `dispatch:ctx_*`) to full node descriptors."""

    def __init__(self, role_records: list[dict] | None = None):
        self._roles_by_handle: dict[str, dict] = {}
        self._roles_by_run: dict[str, dict] = {}
        self._director_node = make_node('director', role='director', label='★ Director', parent_id='owner')
        if role_records:
            self.load_roles(role_records)

    def load_roles(self, role_records: list[dict]) -> None:
        self._roles_by_handle.clear()
        self._roles_by_run.clear()
        for rec in role_records or ():
            if not isinstance(rec, dict):
                continue
            if str(rec.get('state') or '').lower() in ('retired', 'unstarted'):
                continue
            role = str(rec.get('role') or '').lower()
            project = str(rec.get('project') or '')
            if role == 'director':
                node_id, label, parent_id = 'director', '★ Director', 'owner'
            elif role == 'lead' and project:
                node_id, label, parent_id = f'lead:{project}', lead_label(project), 'director'
            else:
                node_id = f'{role or "role"}:{project or rec.get("id") or "seat"}'
                label = str(rec.get('label') or project or role)
                parent_id = 'director'
            route = next(
                (r for r in (rec.get('effective_route'), rec.get('requested_route')) if isinstance(r, dict)),
                {},
            )
            handle_keys = ('terminal', 'terminal_handle', 'handle', 'coordinator_handle')
            primary_handle = ''
            for key in handle_keys:
                h = str(rec.get(key) or '').strip()
                if h:
                    primary_handle = h
                    break
            node = make_node(
                node_id, role=role or 'lead', label=label,
                agent=rec.get('agent') or route.get('agent') or '',
                model=rec.get('model') or route.get('model') or '',
                effort=rec.get('effort') or route.get('effort') or '',
                pool=rec.get('pool') or '', parent_id=parent_id,
                handle=primary_handle,
            )
            if role == 'director':
                self._director_node = node
            for key in handle_keys:
                h = str(rec.get(key) or '').strip()
                if h:
                    self._roles_by_handle[h] = node
            for rkey in ('run', 'run_id'):
                run_id = str(rec.get(rkey) or '').strip()
                if run_id:
                    self._roles_by_run[run_id] = node

    def resolve(self, handle: str, conn: sqlite3.Connection | None = None,
                *, run_id: str = '', dispatch_id: str = '') -> dict:
        return self._resolve(handle, conn, run_id=run_id, dispatch_id=dispatch_id)

    def _resolve(self, handle: str, conn: sqlite3.Connection | None = None,
                 *, run_id: str = '', dispatch_id: str = '', _seen: frozenset[str] = frozenset()) -> dict:
        h = str(handle or '').strip()
        if not h:
            return dict(SYSTEM_NODE)
        low = h.lower()
        if low in _owner_aliases():
            return owner_node()
        if low == 'concierge':
            return dict(CONCIERGE_NODE)
        if low == 'director':
            return dict(self._director_node)
        if h in self._roles_by_handle:
            return dict(self._roles_by_handle[h])
        if h.startswith('run:'):
            rid = h[4:]
            if rid in self._roles_by_run:
                return dict(self._roles_by_run[rid])
        # Orca can reuse a handle or add another dispatch for it between lookups.
        node = self._lookup_sql(h, conn, run_id=run_id, dispatch_id=dispatch_id, _seen=_seen) if conn is not None else None
        return dict(node if node is not None else SYSTEM_NODE)

    def resolve_creator(self, conn: sqlite3.Connection | None, creator_handle: str | None,
                        run_id: str = '', *, _seen: frozenset[str] = frozenset()) -> tuple[str, dict | None]:
        """Resolve a dispatch creator strictly by exact proof or the Run's actual coordinator witness.

        General display aliases (`owner`, `j3w1`, `concierge`, `director`, `run:<id>`) never prove a dispatch
        creator on their own. A nonempty creator handle must prove its own identity via a recorded role handle,
        a recorded dispatch assignee/id, or a recorded Run coordinator handle. Only when creator_handle is empty
        may `runs.coordinator_handle` for `run_id` supply the creator witness.
        """
        creator = str(creator_handle or '').strip()
        if not creator and run_id and conn is not None:
            rrow = self._one(conn, 'SELECT coordinator_handle FROM runs WHERE id = ?', (run_id,))
            if rrow and isinstance(rrow[0], str) and rrow[0].strip():
                creator = rrow[0].strip()
        if not creator or creator in _seen:
            return creator, None
        node = self._resolve_exact_creator(creator, conn, run_id=run_id, _seen=_seen | {creator})
        return creator, node

    def _resolve_exact_creator(self, handle: str, conn: sqlite3.Connection | None = None,
                               *, run_id: str = '', _seen: frozenset[str] = frozenset()) -> dict | None:
        """Prove a dispatch creator without accepting general display aliases (`run:`, `director`, etc.)."""
        if not handle or handle.startswith('run:') or handle.lower() in (_owner_aliases() | {'concierge', 'director'}):
            return None
        if handle in self._roles_by_handle:
            return dict(self._roles_by_handle[handle])
        if conn is None:
            return None
        if run_id:
            coordinator = self._lookup_coordinator(handle, conn, run_id=run_id)
            if coordinator is not None:
                return coordinator
        return (self._lookup_dispatch(handle, conn, run_id=run_id, _seen=_seen)
                or self._lookup_coordinator(handle, conn, run_id=run_id))

    def _lookup_dispatch(self, handle: str, conn: sqlite3.Connection, *, run_id: str = '', dispatch_id: str = '',
                         _seen: frozenset[str] = frozenset()) -> dict | None:
        target_ctx = handle[9:] if handle.startswith('dispatch:') else dispatch_id
        drow = None
        tables = _tables(conn)
        dc_cols = _table_cols(conn, 'dispatch_contexts')
        task_cols = _table_cols(conn, 'tasks')
        if target_ctx:
            drow = self._one(conn, _dispatch_sql(tables, 'WHERE d.id = ? LIMIT 1', dc_cols=dc_cols, task_cols=task_cols),
                             (target_ctx,))
            if drow and run_id and drow[1] and drow[1] != run_id:
                drow = None
        elif not handle.startswith('dispatch:'):
            if run_id:
                rows = self._many(
                    conn,
                    _dispatch_sql(
                        tables,
                        'WHERE (d.assignee_handle = ? OR w.agent_terminal_handle = ?) AND d.run_id = ? '
                        'ORDER BY d.rowid DESC LIMIT 2',
                        dc_cols=dc_cols, task_cols=task_cols,
                    ),
                    (handle, handle, run_id),
                )
            else:
                rows = self._many(
                    conn,
                    _dispatch_sql(
                        tables,
                        'WHERE d.assignee_handle = ? OR w.agent_terminal_handle = ? '
                        'ORDER BY d.rowid DESC LIMIT 2',
                        dc_cols=dc_cols, task_cols=task_cols,
                    ),
                    (handle, handle),
                )
            if len(rows) == 1:
                drow = rows[0]
        if not drow:
            return None
        (ctx_id, drun, _tid, assignee_h, creator_h, start_opts, t_title, d_name,
         spec_text, spec_len, dock_model, task_run, origin) = drow
        opts = _parse_json(start_opts)
        profile = str(opts.get('profile') or '')
        agent, model, effort, _source = dispatch_route(opts, dock_model)
        has_native_origin = bool(isinstance(origin, str) and origin.strip())
        drun_s = str(drun or '').strip()
        task_run_s = str(task_run or '').strip()
        task_run_ok = bool(drun_s and task_run_s and task_run_s == drun_s) if 'run_id' in task_cols else True
        role, _pod_owned, _pod_dispatch, _stated, title = _resolve_dispatch_identity(
            t_title, d_name, spec_text, spec_len, profile, str(ctx_id),
            has_native_origin=has_native_origin, task_run_ok=task_run_ok,
        )
        resolved_handle = str(assignee_h or (handle if not handle.startswith(('dispatch:', 'run:')) else ''))
        seen_next = _seen | ({handle} if handle else set()) | ({resolved_handle} if resolved_handle else set())
        _, parent_node = self.resolve_creator(conn, creator_h, drun or '', _seen=seen_next)
        parent_id = parent_node['id'] if parent_node else ''
        return make_node(
            f'{role}:{ctx_id}', role=role, label=scrub_subject(title, WORKER_LABEL_CHARS),
            agent=agent, model=model, effort=effort, parent_id=parent_id,
            handle=resolved_handle,
        )

    def _lookup_coordinator(self, handle: str, conn: sqlite3.Connection, *, run_id: str = '') -> dict | None:
        tables = _tables(conn)
        if 'run_coordinator_handles' in tables:
            rows = self._many(
                conn,
                'SELECT r.id, r.objective, r.coordinator_handle FROM runs r '
                'WHERE (r.coordinator_handle = ? '
                '       OR EXISTS (SELECT 1 FROM run_coordinator_handles h '
                '                  WHERE h.run_id = r.id AND h.terminal_handle = ?)) '
                "AND (? = '' OR r.id = ?) "
                'ORDER BY r.rowid DESC LIMIT 2',
                (handle, handle, run_id, run_id),
            )
        else:
            rows = self._many(
                conn,
                "SELECT r.id, r.objective, r.coordinator_handle FROM runs r "
                "WHERE r.coordinator_handle = ? AND (? = '' OR r.id = ?) "
                'ORDER BY r.rowid DESC LIMIT 2',
                (handle, run_id, run_id),
            )
        if len(rows) != 1:
            return None
        rid, obj, coord_h = rows[0]
        current_handle = str(coord_h or '').strip()
        if rid in self._roles_by_run:
            node = dict(self._roles_by_run[rid])
            if not node.get('handle') and current_handle:
                node['handle'] = current_handle
            return node
        if current_handle and current_handle in self._roles_by_handle:
            return dict(self._roles_by_handle[current_handle])
        return make_node(
            f'coordinator:{rid}', role='coordinator',
            label=scrub_subject(obj, 48) or rid, parent_id='director',
            handle=current_handle,
        )

    def _lookup_sql(self, handle: str, conn: sqlite3.Connection, *, run_id: str = '', dispatch_id: str = '',
                    _seen: frozenset[str] = frozenset()) -> dict | None:
        # 1. Run handle (`run:<id>`) for general message display resolution (never creator proof)
        target_run = handle[4:] if handle.startswith('run:') else ''
        if target_run:
            row = self._one(conn, 'SELECT id, objective, coordinator_handle FROM runs WHERE id = ?', (target_run,))
            if row:
                rid, obj, ch = row
                if ch and ch in self._roles_by_handle:
                    return dict(self._roles_by_handle[ch])
                return make_node(
                    f'coordinator:{rid}', role='coordinator',
                    label=scrub_subject(obj, 48) or rid, parent_id='director',
                    handle=str(ch or ''),
                )
            return None

        # Run-scoped mail can still name an earlier coordinator after its handle is reused.
        if run_id and not dispatch_id and not handle.startswith('dispatch:'):
            coordinator = self._lookup_coordinator(handle, conn, run_id=run_id)
            if coordinator is not None:
                return coordinator

        # 2. Dispatch handle (`dispatch:<ctx>`) or worker handle in `dispatch_contexts` / `worker_dispatches`
        # 3. Coordinator handle via `run_coordinator_handles` or `runs`
        return (self._lookup_dispatch(handle, conn, run_id=run_id, dispatch_id=dispatch_id, _seen=_seen)
                or self._lookup_coordinator(handle, conn, run_id=run_id))

    @staticmethod
    def _one(conn: sqlite3.Connection, sql: str, params: tuple):
        try:
            return conn.execute(sql, params).fetchone()
        except sqlite3.Error:
            return None

    @staticmethod
    def _many(conn: sqlite3.Connection, sql: str, params: tuple) -> list:
        try:
            return conn.execute(sql, params).fetchall()
        except sqlite3.Error:
            return []


class PendingEventBuffer:
    """Explicitly bounded FIFO buffer for pending comms events with overflow accounting (never silent eviction)."""

    def __init__(self, *, max_events: int = PENDING_RING_MAX):
        self.max_events = max(1, int(max_events))
        self._events: collections.deque[dict] = collections.deque()
        self.dropped_count: int = 0

    def __len__(self) -> int:
        return len(self._events)

    def __bool__(self) -> bool:
        return bool(self._events)

    def extend(self, events: list[dict]) -> int:
        dropped_now = 0
        for ev in events:
            if len(self._events) >= self.max_events:
                self._events.popleft()
                dropped_now += 1
            self._events.append(ev)
        if dropped_now:
            self.dropped_count += dropped_now
        return dropped_now

    def snapshot(self) -> list[dict]:
        return list(self._events)

    def ack(self, count: int) -> int:
        n = min(len(self._events), max(0, int(count)))
        for _ in range(n):
            self._events.popleft()
        return n

    def ack_through_seq(self, committed_seq: int) -> int:
        dropped = 0
        while self._events:
            head_seq = self._events[0].get('seq')
            if isinstance(head_seq, int) and head_seq <= committed_seq:
                self._events.popleft()
                dropped += 1
            else:
                break
        return dropped


class CommsRingPostAppendError(OSError):
    """Raised when events were already committed to the ring file, but post-append permissions or trim failed."""

    def __init__(self, cause: BaseException, *, appended: int):
        super().__init__(str(cause))
        self.__cause__ = cause
        self.cause = cause
        self.appended = appended


def _parse_events_bytes(raw: bytes, *, limit: int = 30, after_seq: int | None = None) -> list[dict]:
    """Parse valid JSON event dicts from raw NDJSON bytes, skipping undecodable or corrupt lines."""
    out = []
    for raw_line in raw.splitlines():
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        try:
            line = raw_line.decode('utf-8')
            ev = json.loads(line)
        except (UnicodeDecodeError, ValueError):
            continue
        if not isinstance(ev, dict) or not isinstance(ev.get('seq'), int):
            continue
        if after_seq is not None and ev['seq'] <= after_seq:
            continue
        out.append(ev)
    out.sort(key=lambda e: e['seq'])
    if after_seq is None and limit >= 0:
        return out[-limit:] if limit else []
    return out


class CommsRingWriter:
    """Bounded append-only NDJSON ring writer (`root:j3w1 0640`, max 100 events)."""

    def __init__(self, path: pathlib.Path = COMMS_PATH, *, max_events: int = RING_MAX, trim_at: int = RING_TRIM_AT):
        self.path = pathlib.Path(path)
        self.max_events = max_events
        self.trim_at = trim_at
        self._pending_rollback_size: int | None = None
        self._line_count = self._count_lines()

    def _count_lines(self) -> int:
        try:
            with self.path.open('rb') as fh:
                return sum(1 for line in fh if line.strip())
        except OSError:
            return 0

    def last_committed_seq(self) -> int | None:
        """Highest integer `seq` currently committed on disk up to any pending rollback boundary."""
        try:
            raw = self.path.read_bytes()
        except OSError:
            return None
        if self._pending_rollback_size is not None:
            raw = raw[:self._pending_rollback_size]
        events = _parse_events_bytes(raw, limit=-1)
        if not events:
            return None
        return max(ev['seq'] for ev in events)

    @staticmethod
    def _owner_gid() -> int | None:
        if os.geteuid() != 0:
            return None
        try:
            return pwd.getpwnam(c.OWNER).pw_gid
        except KeyError:
            return None

    def _ensure_dir(self) -> int | None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        gid = self._owner_gid()
        if gid is not None:
            os.chown(self.path.parent, 0, gid)
            os.chmod(self.path.parent, 0o750)
        return gid

    def _restore_good_boundary(self, fd: int) -> int:
        """Restore any unrolled partial append boundary or trailing partial line before writing."""
        cur_size = os.fstat(fd).st_size
        if self._pending_rollback_size is not None:
            target = self._pending_rollback_size
            if cur_size > target:
                os.ftruncate(fd, target)
            self._pending_rollback_size = None
            cur_size = os.fstat(fd).st_size
        if cur_size > 0:
            try:
                tail = os.pread(fd, 1, cur_size - 1)
            except OSError:
                tail = b'\n'
            if tail != b'\n':
                clean_size = 0
                pos = cur_size
                while pos > 0:
                    start = max(0, pos - 65536)
                    chunk = os.pread(fd, pos - start, start)
                    nl = chunk.rfind(b'\n')
                    if nl >= 0:
                        clean_size = start + nl + 1
                        break
                    pos = start
                os.ftruncate(fd, clean_size)
                cur_size = os.fstat(fd).st_size
        return cur_size

    def ensure_maintenance(self) -> None:
        """Complete deferred boundary rollback, permissions and ring trim without re-appending events."""
        gid = self._ensure_dir()
        if self._pending_rollback_size is not None and self.path.exists():
            fd = os.open(self.path, os.O_RDWR | os.O_NOFOLLOW)
            try:
                self._restore_good_boundary(fd)
            finally:
                os.close(fd)
        if gid is not None and self.path.exists():
            os.chown(self.path, 0, gid)
            os.chmod(self.path, 0o640)
        self._line_count = self._count_lines()
        if self._line_count > self.trim_at:
            self.trim()

    def append_many(self, events: list[dict]) -> int:
        if not events:
            return 0
        gid = self._ensure_dir()
        lines = [json.dumps(ev, separators=(',', ':'), sort_keys=True) + '\n' for ev in events]
        payload = ''.join(lines).encode('utf-8')
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o640)
        appended = False
        try:
            before_size = self._restore_good_boundary(fd)
            view = memoryview(payload)
            written = 0
            try:
                while written < len(view):
                    n = os.write(fd, view[written:])
                    if n <= 0:
                        raise OSError(errno.ENOSPC, 'short write to comms ring')
                    written += n
            except Exception:
                rolled_back = False
                try:
                    if os.fstat(fd).st_size != before_size:
                        os.ftruncate(fd, before_size)
                    rolled_back = True
                except OSError:
                    pass
                if not rolled_back:
                    self._pending_rollback_size = before_size
                raise
            appended = True
            fd_to_close = fd
            fd = -1
            os.close(fd_to_close)
            self._line_count += len(lines)
            if gid is not None:
                os.chown(self.path, 0, gid)
                os.chmod(self.path, 0o640)
            if self._line_count > self.trim_at:
                self.trim()
        except Exception as err:
            if appended:
                raise CommsRingPostAppendError(err, appended=len(lines)) from err
            raise
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        return len(lines)

    def trim(self) -> None:
        gid = self._ensure_dir()
        try:
            raw_bytes = self.path.read_bytes()
        except OSError:
            self._line_count = 0
            return
        raw_lines: list[str] = []
        for raw_ln in raw_bytes.splitlines():
            if not raw_ln.strip():
                continue
            try:
                raw_lines.append(raw_ln.decode('utf-8'))
            except UnicodeDecodeError:
                continue
        kept = raw_lines[-self.max_events:]
        tmp = self.path.with_name('.' + self.path.name + f'.tmp.{os.getpid()}')
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o640)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as fh:
                fd = -1
                fh.write('\n'.join(kept) + ('\n' if kept else ''))
                fh.flush()
                os.fsync(fh.fileno())
                if gid is not None:
                    os.fchown(fh.fileno(), 0, gid)
                os.fchmod(fh.fileno(), 0o640)
            os.replace(tmp, self.path)
        except Exception:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            tmp.unlink(missing_ok=True)
            raise
        self._line_count = len(kept)


def read_events(path: pathlib.Path = COMMS_PATH, *, limit: int = 30, after_seq: int | None = None) -> list[dict]:
    """Read events from comms.ndjson (optionally filtered by `seq > after_seq`, bounded by `limit`)."""
    try:
        raw = pathlib.Path(path).read_bytes()
    except OSError:
        return []
    return _parse_events_bytes(raw, limit=limit, after_seq=after_seq)


def read_events_tail(path: pathlib.Path = COMMS_PATH, *, limit: int = RING_MAX,
                     max_bytes: int = COMMS_MAX_BYTES) -> list[dict]:
    """Read the newest bounded regular-file tail of comms.ndjson for Workboard snapshots.

    Uses a safe regular-file open (`O_NOFOLLOW`, `O_NONBLOCK`, `S_ISREG`), reads at most
    `max_bytes` from the tail of the file, discards an incomplete leading line when seeking
    mid-file, and parses complete trailing entries without capping the shared `read_events()`.
    """
    cap = max(1, int(max_bytes))
    fd = -1
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = os.open(pathlib.Path(path), flags)
    except OSError:
        return []
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return []
        size = info.st_size
        if size <= 0:
            return []
        seeked_mid_line = False
        if size > cap:
            start = size - cap
            try:
                prev = os.pread(fd, 1, start - 1)
            except OSError:
                prev = b''
            seeked_mid_line = prev != b'\n'
            os.lseek(fd, start, os.SEEK_SET)
            with os.fdopen(fd, 'rb') as fh:
                fd = -1
                raw = fh.read(cap)
        else:
            with os.fdopen(fd, 'rb') as fh:
                fd = -1
                raw = fh.read(cap + 1)
            if len(raw) > cap:
                # File grew past cap between fstat and read; keep bounded tail and drop partial head.
                raw = raw[-cap:]
                seeked_mid_line = True
    except OSError:
        return []
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if seeked_mid_line:
        nl = raw.find(b'\n')
        if nl < 0:
            return []
        raw = raw[nl + 1:]
    last_nl = raw.rfind(b'\n')
    if last_nl < 0:
        return []
    raw = raw[:last_nl]
    out = []
    for raw_line in raw.split(b'\n'):
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        try:
            line = raw_line.decode('utf-8')
            ev = json.loads(line)
        except (UnicodeDecodeError, ValueError):
            continue
        if not isinstance(ev, dict) or type(ev.get('seq')) is not int or ev['seq'] < 0:
            continue
        out.append(ev)
    out.sort(key=lambda e: e['seq'])
    if limit >= 0:
        return out[-limit:] if limit else []
    return out


_LIVE_WORKER_STATES = ('starting', 'ready', 'start_unknown', 'stopping', 'stop_unknown')
_PRESENCE = {'working': 'working', 'resting': 'resting', 'prompt': 'prompt', 'gone': 'gone'}


def _roster_state(worker_state, presence) -> str:
    """One live state word from Orca's own dispatch and presence rows; '' when Orca recorded none."""
    if not worker_state:
        return 'queued'
    if worker_state in ('starting', 'start_unknown'):
        return 'starting'
    if worker_state in ('stopping', 'stop_unknown'):
        return 'stopping'
    return _PRESENCE.get(str(presence or ''), '')


_POD_TASK_TITLE = re.compile(r'^\s*\[[^\s\[\]:]+:a\d+(?:\.\d+)*\]', re.I)


def is_pod_task_title(raw_title) -> bool:
    """True when raw `t.task_title` starts with a Pod `[objective:aN]` marker."""
    return isinstance(raw_title, str) and bool(_POD_TASK_TITLE.match(raw_title))


def observed_worker_launch(options) -> dict | bool | None:
    """Return effective launch evidence, False for an invalid claim, or None when absent."""
    if options is None:
        return None
    if not isinstance(options, dict):
        return False
    launch = options.get('launch')
    if launch is None:
        return None
    if not isinstance(launch, dict):
        return False
    route = launch.get('effective')
    if route is None:
        return None
    if not isinstance(route, dict):
        return False
    raw_agent, model, effort = route.get('agent'), route.get('model'), route.get('effort')
    if raw_agent is None and model is None and effort is None:
        return None
    if not om_agents.is_agent(raw_agent):
        return False
    agent = om_agents.normalize(raw_agent)
    if model is None and effort is None:
        return {'agent': agent, 'model': '', 'effort': ''}
    if (not isinstance(model, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,99}', model)
            or (effort is not None and not isinstance(effort, str))):
        return False
    model, effort = _launch_model_effort(agent, model, effort)
    if effort and effort not in ('minimal', 'low', 'med', 'medium', 'high', 'xhigh', 'max', 'ultra'):
        return False
    return {'agent': agent, 'model': model, 'effort': 'medium' if effort == 'med' else effort}


def _observed_worker_placement(options) -> dict | bool | None:
    """Return the bounded startOptions placement fields checked by board placement verification."""
    if options is None:
        return None
    if not isinstance(options, dict):
        return False
    placement = {}
    for key in ('worktree', 'resolvedWorktreeId', 'terminal', 'agent'):
        val = options.get(key)
        if val is None:
            continue
        if not isinstance(val, str) or len(val) > 512:
            return False
        placement[key] = val
    return placement


def _roster_route_evidence(start_options, run, task_run, origin):
    """Only an exact Task's Orca-admitted item origin proves native ownership here."""
    try:
        opts = wake._loads_unique_json((start_options or '{}').encode('utf-8'))
        claim = observed_worker_launch(opts)
        placement = _observed_worker_placement(opts)
    except (AttributeError, ValueError):
        claim = False
        placement = False
    evidence = {} if claim is None else {'observed_launch': claim}
    if placement is not None:
        evidence['observed_placement'] = placement
    # Orca checks --item against the calling bot and an open item before storing origin_ref.
    # Keep the item ID private and leave ordinary dispatches with no recorded origin unknown.
    if run and run == task_run and isinstance(origin, str) and re.fullmatch(r'bot-item:[A-Za-z0-9_-]{1,128}', origin):
        evidence['dispatch_owner'] = 'native'
    return evidence


def _coordinator_handles(conn: sqlite3.Connection, tables: set[str]) -> set[str]:
    """Active Run coordinator terminal handles from Orca's own runs tables."""
    handles: set[str] = set()
    if 'runs' in tables:
        try:
            for (h,) in conn.execute("SELECT DISTINCT coordinator_handle FROM runs WHERE coordinator_handle IS NOT NULL"):
                if isinstance(h, str) and h.strip():
                    handles.add(h.strip())
        except sqlite3.Error:
            pass
    if 'run_coordinator_handles' in tables:
        try:
            for (h,) in conn.execute(
                "SELECT DISTINCT terminal_handle FROM run_coordinator_handles WHERE terminal_handle IS NOT NULL"
            ):
                if isinstance(h, str) and h.strip():
                    handles.add(h.strip())
        except sqlite3.Error:
            pass
    return handles


def _live_roster_with_proofs(conn: sqlite3.Connection, resolver: NodeResolver) -> tuple[list[dict], dict[str, str]]:
    """Return `(public_agents, private_dispatch_proofs)` for live Orca dispatches."""
    tables = _tables(conn)
    standing_handles = set(resolver._roles_by_handle.keys())
    coordinator_handles = _coordinator_handles(conn, tables) - standing_handles
    presence_on, dock_on = 'worker_presence' in tables, 'worker_dock_facts' in tables
    dc_cols = _table_cols(conn, 'dispatch_contexts')
    wd_cols = _table_cols(conn, 'worker_dispatches')
    task_cols = _table_cols(conn, 'tasks')
    pane_expr = 'd.assignee_pane_key' if 'assignee_pane_key' in dc_cols else 'NULL'
    inc_expr = 'd.process_incarnation' if 'process_incarnation' in dc_cols else 'NULL'
    origin_expr = 'd.origin_ref' if 'origin_ref' in dc_cols else 'NULL'
    epoch_expr = 'w.runtime_epoch' if 'runtime_epoch' in wd_cols else 'NULL'
    wt_id_expr = 'w.worktree_id' if 'worktree_id' in wd_cols else 'NULL'
    t_run_expr = 't.run_id' if 'run_id' in task_cols else 'NULL'
    t_status_expr = 't.status' if 'status' in task_cols else 'NULL'
    settled_task_filter = "AND (t.status IS NULL OR t.status NOT IN ('completed', 'failed')) " if 'status' in task_cols else ''
    live_placeholders = ', '.join('?' * len(_LIVE_WORKER_STATES))
    if presence_on:
        handle_expr = "coalesce(nullif(trim(d.assignee_handle), ''), nullif(trim(w.agent_terminal_handle), ''))"
        sub_handle_expr = "coalesce(nullif(trim(d2.assignee_handle), ''), nullif(trim(w2.agent_terminal_handle), ''))"
        sub_settled_filter = "AND (t2.status IS NULL OR t2.status NOT IN ('completed', 'failed')) " if 'status' in task_cols else ''
        superseded_gone_filter = (
            "AND (p.presence IS NULL OR p.presence != 'gone' "
            f"OR {handle_expr} IS NULL OR NOT EXISTS ("
            "SELECT 1 FROM dispatch_contexts d2 "
            "LEFT JOIN worker_dispatches w2 ON w2.dispatch_id = d2.id "
            "LEFT JOIN tasks t2 ON t2.id = d2.task_id "
            "LEFT JOIN worker_presence p2 ON p2.dispatch_id = d2.id "
            "WHERE d2.id != d.id AND d2.status IN ('pending', 'dispatched') "
            f"AND (w2.state IS NULL OR w2.state IN ({live_placeholders})) "
            + sub_settled_filter
            + "AND (p2.presence IS NULL OR p2.presence != 'gone') "
            f"AND {sub_handle_expr} = {handle_expr}"
            ")) "
        )
        gone_rank_expr = "CASE WHEN p.presence = 'gone' THEN 1 ELSE 0 END ASC, "
        params = (*_LIVE_WORKER_STATES, *_LIVE_WORKER_STATES, ROSTER_MAX)
    else:
        superseded_gone_filter = ''
        gone_rank_expr = ''
        params = (*_LIVE_WORKER_STATES, ROSTER_MAX)
    sql = ('SELECT * FROM ('
           'SELECT d.id, d.run_id, d.task_id, d.status, d.assignee_handle, d.creator_handle, d.created_at, '
           'w.state, w.agent_terminal_handle, w.start_options, t.task_title, t.display_name, '
           f'{_spec_select_expr()}, '
           + ('p.presence, ' if presence_on else 'NULL, ') + ('f.model, ' if dock_on else 'NULL, ')
           + f'{pane_expr}, {inc_expr}, {epoch_expr}, {wt_id_expr}, {t_run_expr}, {t_status_expr}, {origin_expr}, '
           + 'd.rowid AS _d_rowid '
           + 'FROM dispatch_contexts d '
           'LEFT JOIN worker_dispatches w ON w.dispatch_id = d.id '
           'LEFT JOIN tasks t ON t.id = d.task_id '
           + ('LEFT JOIN worker_presence p ON p.dispatch_id = d.id ' if presence_on else '')
           + ('LEFT JOIN worker_dock_facts f ON f.dispatch_id = d.id ' if dock_on else '')
           + "WHERE d.status IN ('pending', 'dispatched') "
           f'AND (w.state IS NULL OR w.state IN ({live_placeholders})) '
           + settled_task_filter
           + superseded_gone_filter
           + f'ORDER BY {gone_rank_expr}d.created_at ASC, d.rowid ASC LIMIT ?'
           + ') sub ORDER BY sub.created_at ASC, sub._d_rowid ASC')
    rows = conn.execute(sql, params).fetchall()
    out = []
    proofs: dict[str, str] = {}
    for (ctx_id, run_id, task_id, d_status, assignee_h, creator_h, created_at, w_state, terminal_h, start_opts,
         t_title, d_name, spec_text, spec_len, presence, dock_model, pane_key, proc_incarnation,
         runtime_epoch, worktree_id, task_run, task_status, origin, _d_rowid) in rows:
        opts = _parse_json(start_opts)
        agent, model, effort, route_source = dispatch_route(opts, dock_model)
        profile = str(opts.get('profile') or '').strip()
        has_native_origin = bool(isinstance(origin, str) and origin.strip())
        a_h = str(assignee_h or '').strip()
        t_h = str(terminal_h or '').strip()
        handle_conflict = bool(a_h and t_h and a_h != t_h)
        w_state_s = str(w_state or '').strip()
        partial_ready_handle = bool(w_state_s == 'ready' and (not a_h or not t_h or a_h != t_h))
        handle = '' if handle_conflict else (a_h or t_h)
        run_s = str(run_id or '').strip()
        task_run_s = str(task_run or '').strip()
        task_run_ok = bool(run_s and task_run_s and task_run_s == run_s) if 'run_id' in task_cols else True
        t_status_low = str(task_status or '').strip().lower()
        task_live = t_status_low in ('', 'pending', 'ready', 'dispatched')
        binding_invalid = handle_conflict or partial_ready_handle or not task_run_ok or not task_live
        role, pod_owned, pod_dispatch, stated, title = _resolve_dispatch_identity(
            t_title, d_name, spec_text, spec_len, profile, str(ctx_id),
            has_native_origin=has_native_origin, task_run_ok=(task_run_ok and not binding_invalid),
        )
        protected_tab = bool(handle and handle in standing_handles)
        is_coord_tab = bool(handle and handle in coordinator_handles)
        effective_creator, parent = resolver.resolve_creator(conn, creator_h, run_id or '')
        parent_id = parent['id'] if parent else ''
        parent_handle = (
            str(parent.get('handle') or '')
            if (parent is not None and parent.get('role') in ('coordinator', 'director', 'lead'))
            else effective_creator
        )
        node = make_node(f'{role}:{ctx_id}', role=role, label=scrub_subject(title, WORKER_LABEL_CHARS), agent=agent, model=model,
                         effort=effort, parent_id=parent_id, handle=handle)
        node['route_source'] = route_source if model else ''
        node['worktree'] = dispatch_worktree(opts, worktree_id)
        node['pod_owned'] = pod_owned
        node['pod_dispatch'] = pod_dispatch
        if has_native_origin:
            node['native_origin'] = True
        if binding_invalid:
            node['binding_invalid'] = True
        node['tab_role'] = ('' if protected_tab
                            else 'Coordinator' if is_coord_tab
                            else _resolve_worker_tab_role(profile=profile, stated=stated, title=title, role=role))
        said = None
        if handle:
            said = NodeResolver._one(conn, "SELECT subject, created_at FROM messages WHERE from_handle = ? "
                                           "AND type != 'heartbeat' ORDER BY sequence DESC LIMIT 1", (handle,))
        node.update({
            'dispatch_id': str(ctx_id), 'run_id': str(run_id or ''), 'task_id': str(task_id or ''),
            'parent_handle': parent_handle, 'state': _roster_state(w_state, presence),
            'since': _iso_utc(created_at) if created_at else '',
            'said': scrub_subject(said[0]) if said and said[0] else '',
            'said_at': _iso_utc(said[1]) if said and said[1] else '',
        })
        idx = len(out)
        out.append(node)
        if (str(d_status or '') == 'dispatched' and w_state_s == 'ready'
                and str(presence or '') != 'gone'
                and isinstance(assignee_h, str) and assignee_h and assignee_h == terminal_h):
            proof = wake.roster_dispatch_proof(
                run_id=str(run_id or ''),
                task_id=str(task_id or ''),
                dispatch_id=str(ctx_id or ''),
                runtime_epoch=str(runtime_epoch or ''),
                assignee_handle=assignee_h,
                worker_terminal_handle=terminal_h,
                pane_key=str(pane_key or ''),
                process_incarnation=str(proc_incarnation or ''),
                worktree_id=str(worktree_id or ''),
            )
            if proof is not None:
                proofs[str(idx)] = proof
                node.update(_roster_route_evidence(start_opts, run_id, task_run, origin))
    return out, proofs


_LIVE_ROSTER_PROOFS_TLS = threading.local()


def live_roster(conn: sqlite3.Connection, resolver: NodeResolver) -> list[dict]:
    """The Orca dispatches that are still running, oldest first.

    A dispatch is live while its context is pending or dispatched and its worker has not settled (succeeded, failed,
    stopped or abandoned). Settled and closed work never appears. Each agent carries its real creator handle and the
    node the resolver names for it, its launch route as Orca recorded it, and the subject of its latest message.
    """
    out, proofs = _live_roster_with_proofs(conn, resolver)
    sink = getattr(_LIVE_ROSTER_PROOFS_TLS, 'sink', None)
    if isinstance(sink, dict):
        sink.clear()
        sink.update(proofs)
    return out


def read_roster(path: pathlib.Path = ROSTER_PATH) -> dict | None:
    """The published live roster, or None when it is missing, non-regular, or unreadable."""
    raw, err = wake._read_bounded_bytes(pathlib.Path(path), wake.ROSTER_MAX_BYTES)
    if err is not None or raw is None:
        return None
    try:
        doc = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get('agents'), list) or not isinstance(doc.get('at'), str):
        return None
    return doc


class RosterWriter:
    """Publishes roster.json (`root:j3w1 0640`) only when the live agents or role-read status change."""

    @staticmethod
    def _digest(agents: list[dict], roles_error: str | None = None) -> str:
        err = roles_error if isinstance(roles_error, str) and roles_error else ''
        return json.dumps({'agents': agents, 'roles_error': err}, sort_keys=True)

    def _file_id(self) -> tuple[int, int, int, int] | None:
        try:
            st_info = self.path.lstat()
        except OSError:
            return None
        if not stat.S_ISREG(st_info.st_mode):
            return None
        return (st_info.st_dev, st_info.st_ino, st_info.st_mtime_ns, st_info.st_size)

    def __init__(self, path: pathlib.Path = ROSTER_PATH):
        self.path = pathlib.Path(path)
        current = read_roster(self.path)
        self._last = self._digest(current['agents'], current.get('roles_error')) if current else None
        self._last_file_id = self._file_id() if current else None

    def publish(self, agents: list[dict], *, roles_error: str | None = None) -> bool:
        err = roles_error if isinstance(roles_error, str) and roles_error else None
        body = self._digest(agents, err)
        cur_id = self._file_id()
        if body == self._last and cur_id is not None and cur_id == self._last_file_id:
            return False
        payload = {'v': 1, 'at': _iso_utc(), 'agents': agents}
        if err:
            payload['roles_error'] = err
        # A failed write must leave no companion certifying the previous roster.
        wake.roster_state_path(self.path).unlink(missing_ok=True)
        proj._atomic_publish(self.path, payload)
        self._last = body
        self._last_file_id = self._file_id()
        return True

    def current_file_binding(self) -> tuple[str | None, list[int] | None]:
        """Exact `(sha256, stat_tuple)` of the published `roster.json` on disk (no symlink follow)."""
        before = wake._stat_reg_tuple(self.path, follow_symlinks=False)
        if before is None:
            return None, None
        raw, err = wake._read_bounded_bytes(self.path, wake.ROSTER_MAX_BYTES)
        if err is not None or raw is None:
            return None, None
        after = wake._stat_reg_tuple(self.path, follow_symlinks=False)
        if after != before:
            return None, None
        return hashlib.sha256(raw).hexdigest(), before


_EXCLUDED_TAB_ROLES = frozenset({
    'director', 'lead',
    'owner', 'concierge', 'system', 'worker',
})
_POD_PROFILES_PATH = pathlib.Path(__file__).resolve().parents[2] / 'templates' / 'pod-profiles.json'
_PREFIX_SEP = re.compile(r'\s*(?:\u2502|·|:\s)\s*')
_ROUTE_TOKEN_RE = re.compile(
    r'(?:^|\s)(?:[a-z0-9][a-z0-9._-]*/)?(?:opus|sonnet|fable|neon|helium|hydrogen|sol|terra|astra)/'
    r'(?:low|med|medium|high|xhigh|max|ultra)(?=\s|$|[·\u2502:,;])',
    re.I,
)
_BRACKET_BLOCK_RE = re.compile(r'\[[^\]]*\]')
_ID_TOKEN_RE = re.compile(
    r'\b(?:worker-task_[0-9a-f]+|task_[0-9a-f]+|ctx_[A-Za-z0-9_-]+|run_[A-Za-z0-9_-]+|'
    r'term_[A-Za-z0-9_-]+|op-[0-9a-f]{12}|pod-coord-[A-Za-z0-9_-]+|pes-\d+|'
    r'(?:issue-\d+|\d+|[A-Za-z0-9._-]+):a\d+(?:\.\d+)*|'
    r'issue-\d+\s+a\d+(?:\.\d+)*|a\d+(?:\.\d+)*|'
    r'(?=[0-9a-f]*[0-9])(?=[0-9a-f]*[a-f])[0-9a-f]{12,64})\b|'
    r'\b(?:refs/heads/|om/|orca/|agent/|hermes/)\S+',
    re.I,
)
_RAW_PROFILE_RE = re.compile(
    r'\b(?:build-fast|build-deep|ui-light|ui-design|review-fast|review-deep|scout-fast|scout-deep)\b',
    re.I,
)
_HANDLE = re.compile(r'term_[A-Za-z0-9-]{1,96}\Z')       # om_roles_thin.HANDLE: an Orca terminal handle, nothing else


def _load_worker_tab_roles() -> dict[str, str]:
    roles: dict[str, str] = {}
    for candidate in (_POD_PROFILES_PATH, c.INSTALLED / 'templates' / 'pod-profiles.json'):
        try:
            doc = json.loads(candidate.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        raw = doc.get('tab_roles') if isinstance(doc, dict) else None
        if isinstance(raw, dict):
            for k, v in raw.items():
                if isinstance(k, str) and isinstance(v, str):
                    kl, vs = k.strip().lower(), v.strip()
                    if kl and vs and kl not in _EXCLUDED_TAB_ROLES and vs.lower() not in _EXCLUDED_TAB_ROLES:
                        roles[kl] = vs
            break
    for alias, canonical in (
        ('coordinator', 'Coordinator'),
        ('builder', 'Builder'),
        ('reviewer', 'Reviewer'),
        ('scout', 'Scout'),
        ('analyst', 'Analyst'),
        ('challenger', 'Challenger'),
    ):
        roles.setdefault(alias, canonical)
    for label in list(roles.values()):
        roles.setdefault(label.lower(), label)
    return roles


_WORKER_TAB_ROLES = _load_worker_tab_roles()


def _lookup_tab_role(token: str) -> str:
    key = str(token or '').strip().lower()
    if not key or key in _EXCLUDED_TAB_ROLES:
        return ''
    return _WORKER_TAB_ROLES.get(key, '')


def _resolve_worker_tab_role(*, profile: str = '', stated: str = '', title: str = '', role: str = '') -> str:
    prof_low = str(profile or '').strip().lower()
    role_low = str(role or '').strip().lower()
    stated_low = str(stated or '').strip().lower()
    standing = _EXCLUDED_TAB_ROLES - {'worker'}
    if prof_low in standing or role_low in standing:
        return ''
    if stated_low:
        first_stated = re.split(r'[\s·\u2502:/(]+', stated_low, maxsplit=1)[0]
        if stated_low in _EXCLUDED_TAB_ROLES or first_stated in _EXCLUDED_TAB_ROLES:
            return ''
    if prof_low:
        found = _lookup_tab_role(prof_low)
        if found:
            return found
    if stated_low:
        found = _lookup_tab_role(stated_low)
        if found:
            return found
        first_token = re.split(r'[\s·\u2502:/]+', stated_low, maxsplit=1)[0]
        found = _lookup_tab_role(first_token)
        if found:
            return found
    stripped_title = str(title or '').strip()
    m = _PREFIX_SEP.search(stripped_title)
    if m:
        head = stripped_title[:m.start()].strip().lower()
        if head in standing:
            return ''
        found = _lookup_tab_role(head)
        if found:
            return found
    return _lookup_tab_role(role_low)


def worktree_project(path, repos, *, home: pathlib.Path | None = None) -> str | None:
    """The registered project of a task worktree that is exactly `~/worktrees/<project>/<task>`, with both of the
    project's folders present (Native(project) mounts them read-write and cannot start without them); None for
    any other path."""
    home = pathlib.Path(home) if home is not None else c.HOME
    if not isinstance(path, str) or not path.startswith('/') or '\0' in path:
        return None
    try:
        parts = pathlib.PurePosixPath(path).relative_to(home / 'worktrees').parts
    except ValueError:
        return None
    if len(parts) != 2 or any(part in ('', '.', '..') for part in parts) or parts[0] not in set(repos or ()):
        return None
    if not (home / 'dev' / parts[0]).is_dir() or not (home / 'worktrees' / parts[0]).is_dir():
        return None
    return parts[0]


def _read_truncated_metadata_generation(conn: sqlite3.Connection, tables: set[str], *,
                                        live_cap: int = LIVE_METADATA_CAP,
                                        op_budget: int = LIVE_METADATA_OP_BUDGET) -> dict:
    """Bounded native metadata generation for truncated rosters (`>= ROSTER_MAX` live workers) on the existing connection.

    Prefers Orca's O(1) `worker_dock_revision` counter when present and combines it with a strictly bounded
    live-only dispatch/dock query guarded by a scoped SQLite VM progress handler (bounding actual SQLite work
    including filtering/sorting before `LIMIT`, never scanning unbounded closed history). Always cleans up
    the progress handler on exit and returns honest incomplete evidence when truncated or work-bounded.
    """
    cap = max(1, int(live_cap))
    eff_budget = max(0, int(op_budget))
    dock_rev: int | None = None
    if 'worker_dock_revision' in tables:
        row = NodeResolver._one(conn, 'SELECT revision FROM worker_dock_revision WHERE id = 1', ())
        if row is not None and type(row[0]) is int:
            dock_rev = row[0]

    presence_on = 'worker_presence' in tables
    dock_on = 'worker_dock_facts' in tables
    dock_cols: set[str] = set()
    if dock_on:
        try:
            dock_cols = {
                str(r[1]) for r in conn.execute('PRAGMA table_info(worker_dock_facts)').fetchall()
                if len(r) > 1 and isinstance(r[1], str)
            }
        except sqlite3.Error:
            dock_cols = set()

    task_cols = _table_cols(conn, 'tasks')
    settled_task_filter = "AND (t.status IS NULL OR t.status NOT IN ('completed', 'failed')) " if 'status' in task_cols else ''
    dock_model_expr = 'f.model' if (dock_on and 'model' in dock_cols) else 'NULL'
    dock_state_expr = 'f.state' if (dock_on and 'state' in dock_cols) else 'NULL'
    dock_changed_expr = 'f.changed_at' if (dock_on and 'changed_at' in dock_cols) else 'NULL'
    sql = (
        'SELECT d.id, d.run_id, d.task_id, d.status, d.assignee_handle, d.creator_handle, '
        'w.state, w.agent_terminal_handle, w.start_options, '
        + ('p.presence, ' if presence_on else 'NULL, ')
        + f'{dock_model_expr}, {dock_state_expr}, {dock_changed_expr} '
        'FROM dispatch_contexts d '
        'LEFT JOIN worker_dispatches w ON w.dispatch_id = d.id '
        'LEFT JOIN tasks t ON t.id = d.task_id '
        + ('LEFT JOIN worker_presence p ON p.dispatch_id = d.id ' if presence_on else '')
        + ('LEFT JOIN worker_dock_facts f ON f.dispatch_id = d.id ' if dock_on else '')
        + "WHERE d.status IN ('pending', 'dispatched') "
        'AND (w.state IS NULL OR w.state IN (' + ', '.join('?' * len(_LIVE_WORKER_STATES)) + ')) '
        + settled_task_filter
        + 'ORDER BY d.created_at ASC, d.rowid ASC LIMIT ?'
    )
    has_progress = callable(getattr(conn, 'set_progress_handler', None)) and eff_budget > 0
    budget_exceeded = False
    if has_progress:
        step = max(1, min(LIVE_METADATA_PROGRESS_STEP, eff_budget))
        max_ticks = max(1, (eff_budget + step - 1) // step)
        ticks = [0]

        def _progress() -> int:
            ticks[0] += 1
            if ticks[0] > max_ticks:
                nonlocal budget_exceeded
                budget_exceeded = True
                return 1
            return 0

        conn.set_progress_handler(_progress, step)
    try:
        rows = conn.execute(sql, (*_LIVE_WORKER_STATES, cap + 1)).fetchall()
    except sqlite3.Error:
        if dock_rev is not None:
            return {
                'status': 'partial',
                'authoritative': False,
                'source': 'dock-revision',
                'dock_revision': dock_rev,
                'token': f'dock-rev:{dock_rev}',
                'truncated': True,
                'budget_exceeded': budget_exceeded,
            }
        return {
            'status': 'unknown',
            'authoritative': False,
            'source': 'unknown',
            'dock_revision': None,
            'token': None,
            'truncated': True,
            'budget_exceeded': budget_exceeded,
        }
    finally:
        if has_progress:
            try:
                conn.set_progress_handler(None, 0)
            except sqlite3.Error:
                pass

    overflow = len(rows) > cap
    bounded = rows[:cap]
    digest = hashlib.sha256(
        json.dumps(
            [[str(col or '') for col in r] for r in bounded],
            separators=(',', ':'),
        ).encode('utf-8')
    ).hexdigest()
    if not overflow:
        source = 'dock-revision+live-meta' if dock_rev is not None else 'live-meta'
        return {
            'status': 'ok',
            'authoritative': True,
            'source': source,
            'dock_revision': dock_rev,
            'token': f'meta:{dock_rev}:{digest}',
            'truncated': True,
            'live_count': len(bounded),
        }
    if dock_rev is not None:
        return {
            'status': 'partial',
            'authoritative': False,
            'source': 'dock-revision',
            'dock_revision': dock_rev,
            'token': f'dock-rev:{dock_rev}:{digest}',
            'truncated': True,
            'live_count': len(rows),
        }
    return {
        'status': 'unknown',
        'authoritative': False,
        'source': 'unknown',
        'dock_revision': None,
        'token': None,
        'truncated': True,
        'live_count': len(rows),
    }


_SQLITE_OPEN_MAIN_DB = 0x00000100
_SQLITE_FCNTL_HAS_MOVED = 20
_BOUND_VFS_NAME = b'om_bound_ro'
_BOUND_VFS_LOCK = threading.Lock()
_BOUND_VFS_TLS = threading.local()
_BOUND_VFS_STATE: dict[str, object] = {}


class _SqliteIoMethods(ctypes.Structure):
    _fields_ = [
        ('iVersion', ctypes.c_int),
        ('xClose', ctypes.c_void_p),
        ('xRead', ctypes.c_void_p),
        ('xWrite', ctypes.c_void_p),
        ('xTruncate', ctypes.c_void_p),
        ('xSync', ctypes.c_void_p),
        ('xFileSize', ctypes.c_void_p),
        ('xLock', ctypes.c_void_p),
        ('xUnlock', ctypes.c_void_p),
        ('xCheckReservedLock', ctypes.c_void_p),
        ('xFileControl', ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p)),
    ]


class _SqliteFile(ctypes.Structure):
    _fields_ = [('pMethods', ctypes.POINTER(_SqliteIoMethods))]


_SQLITE_XOPEN_TYPE = ctypes.CFUNCTYPE(
    ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_int),
)


class _SqliteVfs(ctypes.Structure):
    _fields_ = [
        ('iVersion', ctypes.c_int),
        ('szOsFile', ctypes.c_int),
        ('mxPathname', ctypes.c_int),
        ('pNext', ctypes.c_void_p),
        ('zName', ctypes.c_char_p),
        ('pAppData', ctypes.c_void_p),
        ('xOpen', _SQLITE_XOPEN_TYPE),
        ('xDelete', ctypes.c_void_p),
        ('xAccess', ctypes.c_void_p),
        ('xFullPathname', ctypes.c_void_p),
        ('xDlOpen', ctypes.c_void_p),
        ('xDlError', ctypes.c_void_p),
        ('xDlSym', ctypes.c_void_p),
        ('xDlClose', ctypes.c_void_p),
        ('xRandomness', ctypes.c_void_p),
        ('xSleep', ctypes.c_void_p),
        ('xCurrentTime', ctypes.c_void_p),
        ('xGetLastError', ctypes.c_void_p),
        ('xCurrentTimeInt64', ctypes.c_void_p),
        ('xSetSystemCall', ctypes.c_void_p),
        ('xGetSystemCall', ctypes.c_void_p),
        ('xNextSystemCall', ctypes.c_void_p),
    ]


def _ensure_bound_sqlite_vfs() -> str | None:
    """Register a thin read-only shim over SQLite's `unix` VFS so each connection exposes its own `sqlite3_file*`.

    Keeps full `unix` VFS WAL/SHM visibility while allowing `SQLITE_FCNTL_HAS_MOVED` on the exact open
    main database handle that supplied the query rows (catching pathname replacement + rollback around connect).
    """
    if _BOUND_VFS_STATE.get('ready') is True:
        return _BOUND_VFS_NAME.decode('ascii')
    with _BOUND_VFS_LOCK:
        if _BOUND_VFS_STATE.get('ready') is True:
            return _BOUND_VFS_NAME.decode('ascii')
        try:
            libname = ctypes.util.find_library('sqlite3') or 'libsqlite3.so.0'
            lib = ctypes.CDLL(libname)
            lib.sqlite3_vfs_find.argtypes = [ctypes.c_char_p]
            lib.sqlite3_vfs_find.restype = ctypes.POINTER(_SqliteVfs)
            lib.sqlite3_vfs_register.argtypes = [ctypes.POINTER(_SqliteVfs), ctypes.c_int]
            lib.sqlite3_vfs_register.restype = ctypes.c_int
            base_ptr = lib.sqlite3_vfs_find(b'unix')
            if not base_ptr:
                return None
            orig_xopen = base_ptr.contents.xOpen

            def _bound_xopen(_pvfs, zname, pfile, flags, poutflags):
                rc = orig_xopen(base_ptr, zname, pfile, flags, poutflags)
                if rc == 0 and (flags & _SQLITE_OPEN_MAIN_DB):
                    cap = getattr(_BOUND_VFS_TLS, 'capture', None)
                    if cap is not None:
                        opened_path = ctypes.string_at(zname) if zname else b''
                        cap.append((int(pfile), opened_path))
                return rc

            xopen_cb = _SQLITE_XOPEN_TYPE(_bound_xopen)
            shim = _SqliteVfs()
            ctypes.memmove(ctypes.byref(shim), base_ptr, ctypes.sizeof(_SqliteVfs))
            shim.pNext = None
            shim.zName = _BOUND_VFS_NAME
            shim.xOpen = xopen_cb
            if lib.sqlite3_vfs_register(ctypes.byref(shim), 0) != 0:
                return None
            # Keep strong references alive for process lifetime so SQLite's VFS list never sees freed memory.
            _BOUND_VFS_STATE.update(ready=True, lib=lib, base_ptr=base_ptr, orig_xopen=orig_xopen,
                                    xopen_cb=xopen_cb, shim=shim)
            return _BOUND_VFS_NAME.decode('ascii')
        except (OSError, AttributeError, ValueError, TypeError):
            return None


def _sqlite_file_has_moved(pfile_addr: int | None) -> bool | None:
    """Query `SQLITE_FCNTL_HAS_MOVED` directly on the connection's open main `sqlite3_file*`.

    Returns `False` only when SQLite confirms the open file's `(st_dev, st_ino)` matches its pathname now;
    `True` when replaced, unlinked, or rolled back to a different inode; `None` when authority cannot be shown.
    """
    if not isinstance(pfile_addr, int) or pfile_addr <= 0:
        return None
    try:
        sfile = ctypes.cast(pfile_addr, ctypes.POINTER(_SqliteFile)).contents
        if not sfile.pMethods:
            return None
        moved = ctypes.c_int(-1)
        rc = sfile.pMethods.contents.xFileControl(pfile_addr, _SQLITE_FCNTL_HAS_MOVED, ctypes.byref(moved))
        if rc != 0:
            return None
        return moved.value != 0
    except (OSError, ValueError, TypeError, ctypes.ArgumentError):
        return None


def _open_reg_identity(path: pathlib.Path) -> tuple[int | None, tuple[int, int] | None]:
    """Open a regular file non-blockingly and return `(fd, (st_dev, st_ino))` to pin its inode during a read."""
    fd = -1
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | getattr(os, 'O_NONBLOCK', 0))
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            os.close(fd)
            return None, None
        return fd, (info.st_dev, info.st_ino)
    except (OSError, ValueError, TypeError):
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        return None, None


def _reg_file_identity(path: pathlib.Path) -> tuple[int, int] | None:
    try:
        st_info = path.stat()
        if not stat.S_ISREG(st_info.st_mode):
            return None
        return (st_info.st_dev, st_info.st_ino)
    except (OSError, ValueError, TypeError):
        return None


class _DbInodePin:
    """Read-only descriptor pin on the orchestration DB inode while the daemon trusts its companion.

    Holds one descriptor in steady state, two briefly across an identity change: when `path` moves to a
    new inode while the on-disk `ok` companion still claims the old inode, `acquire()` opens the new
    descriptor first and keeps the claimed old descriptor open until the companion is rewritten (with
    the new identity or `unavailable`) or removed.
    """

    def __init__(self) -> None:
        self._fd: int | None = None
        self._path: pathlib.Path | None = None
        self._claimed_fd: int | None = None
        self._claimed_id: tuple[int, int] | None = None

    @staticmethod
    def _close_fd(fd: int | None) -> None:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    @staticmethod
    def _fstat_reg(fd: int) -> tuple[int, int] | None:
        try:
            info = os.fstat(fd)
        except OSError:
            return None
        if not stat.S_ISREG(info.st_mode):
            return None
        return (info.st_dev, info.st_ino)

    def has_open_fd(self) -> bool:
        return self._fd is not None or self._claimed_fd is not None

    def held_identity(self) -> tuple[int, int] | None:
        """Return `(st_dev, st_ino)` from `os.fstat` of the active descriptor, or None if none is held."""
        if self._fd is None:
            return None
        ident = self._fstat_reg(self._fd)
        if ident is None:
            self._close_fd(self._fd)
            self._fd = None
            self._path = None
            return None
        return ident

    def commit_claimed(self, claimed_id: tuple[int, int] | None) -> None:
        """Record the inode claimed by the on-disk `ok` companion and release any superseded descriptor."""
        if claimed_id is None:
            self.clear_claim()
            return
        self._claimed_id = claimed_id
        if self._claimed_fd is not None:
            c_id = self._fstat_reg(self._claimed_fd)
            if c_id != claimed_id or self.held_identity() == claimed_id:
                self._close_fd(self._claimed_fd)
                self._claimed_fd = None

    def clear_claim(self) -> None:
        """Clear the companion claim (e.g. after writing `unavailable`) and release any superseded descriptor."""
        self._claimed_id = None
        if self._claimed_fd is not None:
            self._close_fd(self._claimed_fd)
            self._claimed_fd = None

    def close(self) -> None:
        """Close every held descriptor (active and superseded) and clear companion claim state."""
        fd, claimed_fd = self._fd, self._claimed_fd
        self._fd = None
        self._path = None
        self._claimed_fd = None
        self._claimed_id = None
        self._close_fd(fd)
        if claimed_fd is not None and claimed_fd != fd:
            self._close_fd(claimed_fd)

    def acquire(self, path: pathlib.Path) -> tuple[int, int] | None:
        """Pin `path` (one descriptor in steady state, two briefly), returning its `fstat` `(st_dev, st_ino)`.

        Reuses the active descriptor while `path` and its current `(st_dev, st_ino)` match `fstat`. On a
        path or inode change while the on-disk `ok` companion still claims the old inode, opens the new
        descriptor first and retains the claimed old descriptor until `commit_claimed()`, `clear_claim()`,
        or `close()`. A subsequent identity change while a companion write is still pending replaces only
        the unclaimed active descriptor so at most two descriptors are ever open. Leaves closing on a
        missing path to the caller so an existing `ok` companion can be marked `unavailable` before
        releasing the old inode.
        """
        cur_id = _reg_file_identity(path)
        if cur_id is None:
            return None
        if self._fd is not None and self._path == path:
            held_id = self.held_identity()
            if held_id == cur_id:
                return held_id
        else:
            held_id = self.held_identity() if self._fd is not None else None

        claimed_id_live: tuple[int, int] | None = None
        if self._claimed_fd is not None:
            claimed_id_live = self._fstat_reg(self._claimed_fd)
            if claimed_id_live is None:
                self._close_fd(self._claimed_fd)
                self._claimed_fd = None
            elif claimed_id_live == cur_id:
                self._close_fd(self._fd)
                self._fd = self._claimed_fd
                self._claimed_fd = None
                self._path = path
                return claimed_id_live

        if (self._fd is not None and self._claimed_fd is None
                and self._claimed_id is not None and held_id == self._claimed_id):
            new_fd, new_id = _open_reg_identity(path)
            if new_fd is None or new_id is None:
                return None
            if new_id == held_id:
                self._close_fd(new_fd)
                self._path = path
                return held_id
            self._claimed_fd = self._fd
            self._fd = new_fd
            self._path = path
            return new_id

        if self._fd is not None:
            self._close_fd(self._fd)
            self._fd = None
            self._path = None
        new_fd, new_id = _open_reg_identity(path)
        if new_fd is None or new_id is None:
            return None
        if self._claimed_fd is not None and claimed_id_live is not None and new_id == claimed_id_live:
            self._close_fd(new_fd)
            self._fd = self._claimed_fd
            self._claimed_fd = None
            self._path = path
            return new_id
        self._fd = new_fd
        self._path = path
        return new_id


class CommsTailer:
    """Cursor-based read-only Orca SQLite tailer (messages + worker_dispatches)."""

    def __init__(self, db_path: pathlib.Path | None = ORCA_DB_PATH, *,
                 conn: sqlite3.Connection | None = None,
                 resolver: NodeResolver | None = None,
                 initial_limit: int = 30,
                 ring_path: pathlib.Path | None = None,
                 live_metadata_cap: int = LIVE_METADATA_CAP,
                 live_metadata_op_budget: int = LIVE_METADATA_OP_BUDGET,
                 db_pin: _DbInodePin | None = None):
        self.db_path = pathlib.Path(db_path) if db_path is not None else None
        self._fixed_conn = conn
        self._db_pin = db_pin
        self.resolver = resolver or NodeResolver()
        self.last_msg_seq: int = 0
        self.last_seq: int = 0
        self._seen_dispatches: dict[str, str] = {}
        self.last_dispatch_digest: str = ''
        self.live_metadata_cap: int = max(1, int(live_metadata_cap))
        self.live_metadata_op_budget: int = max(0, int(live_metadata_op_budget))
        self.last_roster_meta: dict = {
            'status': 'unknown',
            'authoritative': False,
            'source': 'initial',
            'dock_revision': None,
            'token': None,
            'truncated': False,
            'db_identity': None,
        }
        self._initialized = False
        self._dispatches_baselined = False
        self.has_more: bool = False
        self._initial_limit = max(0, int(initial_limit))
        if ring_path is not None:
            self.seed_from_ring(ring_path)

    def seed_from_ring(self, ring_path: pathlib.Path | None = COMMS_PATH, *,
                       events: list[dict] | None = None) -> bool:
        """Seed seq/message cursors and seen dispatches from existing comms.ndjson so restarts never duplicate."""
        existing = list(events) if events is not None else read_events(ring_path, limit=-1)
        if not existing:
            return False
        max_seq = max(int(e['seq']) for e in existing if isinstance(e.get('seq'), int))
        self.last_seq = max(self.last_seq, max_seq)
        msg_seqs = [
            int(e['meta']['msg_seq'])
            for e in existing
            if isinstance(e.get('meta'), dict) and isinstance(e['meta'].get('msg_seq'), int)
        ]
        if not msg_seqs:
            msg_seqs = [
                int(e['seq'])
                for e in existing
                if e.get('source') == 'orca' and isinstance(e.get('seq'), int)
            ]
        if msg_seqs:
            self.last_msg_seq = max(self.last_msg_seq, max(msg_seqs))
        for ev in existing:
            if ev.get('source') == 'orca_dispatch':
                meta = ev.get('meta') if isinstance(ev.get('meta'), dict) else {}
                did = str(meta.get('dispatch_id') or '').strip()
                if not did and isinstance(ev.get('id'), str) and ev['id'].startswith('dispatch:'):
                    did = ev['id'][9:]
                if did:
                    raw_type = str(ev.get('raw_type') or '')
                    self._seen_dispatches[did] = raw_type.split(':', 1)[1] if ':' in raw_type else 'ready'
        self._initialized = True
        self._dispatches_baselined = False
        return True

    def _open_ro(self) -> sqlite3.Connection | None:
        if self._fixed_conn is not None:
            return self._fixed_conn
        if self.db_path is None:
            return None
        pre_fd: int | None = None
        if self._db_pin is not None:
            pre_id = self._db_pin.acquire(self.db_path)
            if pre_id is None:
                return None
        else:
            pre_fd, pre_id = _open_reg_identity(self.db_path)
            if pre_fd is None or pre_id is None:
                return None
        conn: sqlite3.Connection | None = None
        try:
            abs_path = os.path.abspath(str(self.db_path))
            if '\x00' in abs_path:
                return None
            uri = f'file:{_uri_quote(abs_path, safe="/")}?mode=ro'
            conn = sqlite3.connect(uri, uri=True, timeout=0.5)
            conn.execute('PRAGMA query_only = ON')
            return conn
        except (sqlite3.Error, OSError, ValueError, TypeError):
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            return None
        finally:
            if pre_fd is not None:
                try:
                    os.close(pre_fd)
                except OSError:
                    pass

    def _read_roster_on_conn(self, conn: sqlite3.Connection) -> tuple[list[dict], dict]:
        raw_proofs: dict[str, str] = {}
        _LIVE_ROSTER_PROOFS_TLS.sink = raw_proofs
        try:
            agents = live_roster(conn, self.resolver)
        finally:
            _LIVE_ROSTER_PROOFS_TLS.sink = None
        out, dispatch_proofs = agents, raw_proofs
        if wake.roster_dispatch_count(out) >= ROSTER_MAX:
            meta = _read_truncated_metadata_generation(
                conn, _tables(conn), live_cap=self.live_metadata_cap,
                op_budget=self.live_metadata_op_budget,
            )
        else:
            meta = {
                'status': 'ok',
                'authoritative': True,
                'source': 'roster',
                'dock_revision': None,
                'token': None,
                'truncated': False,
            }
        meta['dispatch_proofs'] = dispatch_proofs
        return out, meta

    def roster(self) -> list[dict] | None:
        """The live roster bound to the exact DB incarnation that supplied it; None when unavailable or replacement races."""
        if self._fixed_conn is not None:
            try:
                out, meta = self._read_roster_on_conn(self._fixed_conn)
                cur_id = _reg_file_identity(self.db_path) if self.db_path is not None else None
                meta['db_identity'] = [cur_id[0], cur_id[1]] if cur_id is not None else None
                meta['db_generation'] = wake.db_generation(self.db_path) if self.db_path is not None else None
                self.last_roster_meta = meta
                return out
            except sqlite3.Error:
                self.last_roster_meta = {
                    'status': 'unavailable',
                    'authoritative': False,
                    'source': 'unavailable',
                    'dock_revision': None,
                    'token': None,
                    'truncated': False,
                    'db_identity': None,
                    'db_generation': None,
                    'dispatch_proofs': {},
                }
                return None

        if self.db_path is None:
            self.last_roster_meta = {
                'status': 'unavailable',
                'authoritative': False,
                'source': 'unavailable',
                'dock_revision': None,
                'token': None,
                'truncated': False,
                'db_identity': None,
                'db_generation': None,
                'dispatch_proofs': {},
            }
            return None

        vfs_name = _ensure_bound_sqlite_vfs()
        if vfs_name is None:
            self.last_roster_meta = {
                'status': 'unavailable',
                'authoritative': False,
                'source': 'unproven',
                'dock_revision': None,
                'token': None,
                'truncated': False,
                'db_identity': None,
                'db_generation': None,
                'dispatch_proofs': {},
            }
            return None

        raced = False
        schema_missing = False
        unproven = False
        abs_db_uri = f'file:{_uri_quote(os.path.abspath(str(self.db_path)), safe="/")}?mode=ro&vfs={vfs_name}'
        for _attempt in range(3):
            if self._db_pin is not None:
                pre_fd: int | None = None
                pre_id = self._db_pin.acquire(self.db_path)
                if pre_id is None:
                    break
            else:
                pre_fd, pre_id = _open_reg_identity(self.db_path)
                if pre_fd is None or pre_id is None:
                    break
            conn: sqlite3.Connection | None = None
            pfile_addr: int | None = None
            try:
                captured: list[tuple[int, bytes]] = []
                _BOUND_VFS_TLS.capture = captured
                try:
                    conn = sqlite3.connect(abs_db_uri, uri=True, timeout=0.5)
                finally:
                    _BOUND_VFS_TLS.capture = None
                if len(captured) != 1:
                    unproven = True
                    break
                pfile_addr, opened_raw = captured[0]
                opened_path = pathlib.Path(os.fsdecode(opened_raw)) if opened_raw else None
                if opened_path is None:
                    unproven = True
                    break
                conn.execute('PRAGMA query_only = ON')
                conn.execute('BEGIN DEFERRED')
                moved_pre = _sqlite_file_has_moved(pfile_addr)
                cur_pre = _reg_file_identity(self.db_path)
                opened_pre = _reg_file_identity(opened_path)
                pre_gen = wake.db_generation(self.db_path)
                moved_pre_confirm = _sqlite_file_has_moved(pfile_addr)
                if moved_pre is None or moved_pre_confirm is None:
                    unproven = True
                    break
                if (moved_pre or moved_pre_confirm or cur_pre != pre_id or opened_pre != pre_id
                        or (pre_gen is not None and pre_gen['db'][:2] != [pre_id[0], pre_id[1]])):
                    raced = True
                    continue
                out, meta = self._read_roster_on_conn(conn)
                moved_post = _sqlite_file_has_moved(pfile_addr)
                cur_post = _reg_file_identity(self.db_path)
                opened_post = _reg_file_identity(opened_path)
                post_gen = wake.db_generation(self.db_path)
                moved_post_confirm = _sqlite_file_has_moved(pfile_addr)
                if moved_post is None or moved_post_confirm is None:
                    unproven = True
                    break
                if (moved_post or moved_post_confirm or cur_post != pre_id or opened_post != pre_id
                        or (post_gen is not None and post_gen['db'][:2] != [pre_id[0], pre_id[1]])):
                    raced = True
                    continue
                meta['db_identity'] = [pre_id[0], pre_id[1]]
                if pre_gen is not None and post_gen == pre_gen:
                    meta['db_generation'] = pre_gen
                    self.last_roster_meta = meta
                    return out
                if _attempt < 2:
                    continue
                meta['db_generation'] = None
                meta['dispatch_proofs'] = {}
                self.last_roster_meta = meta
                return out
            except sqlite3.Error as exc:
                moved_err = _sqlite_file_has_moved(pfile_addr) if pfile_addr is not None else False
                if moved_err is True or _reg_file_identity(self.db_path) != pre_id:
                    raced = True
                    continue
                if conn is not None:
                    try:
                        tbls = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
                        if 'dispatch_contexts' not in tbls:
                            schema_missing = True
                    except sqlite3.Error:
                        if 'no such table: dispatch_contexts' in str(exc).lower():
                            schema_missing = True
                break
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except sqlite3.Error:
                        pass
                if pre_fd is not None:
                    try:
                        os.close(pre_fd)
                    except OSError:
                        pass

        source = ('db-replaced' if raced else 'schema-unavailable' if schema_missing
                  else 'unproven' if unproven else 'unavailable')
        self.last_roster_meta = {
            'status': 'unavailable',
            'authoritative': False,
            'source': source,
            'dock_revision': None,
            'token': None,
            'truncated': False,
            'db_identity': None,
            'db_generation': None,
            'dispatch_proofs': {},
        }
        return None

    def _next_seq(self, candidate: int | None = None) -> int:
        if isinstance(candidate, int) and candidate > self.last_seq:
            self.last_seq = candidate
        else:
            self.last_seq += 1
        return self.last_seq

    def poll(self) -> list[dict]:
        """Read newly arrived messages & worker dispatches; returns normalized scrubbed events."""
        self.has_more = False
        conn = self._open_ro()
        if conn is None:
            return []
        close_after = self._fixed_conn is None
        events: list[dict] = []
        try:
            if not self._initialized:
                self._initialized = True
                if self._initial_limit > 0:
                    rows = conn.execute(
                        'SELECT m.id, m.run_id, m.from_handle, m.to_handle, m.subject, m.type, '
                        'm.priority, m.payload, m.sequence, m.created_at, p.dispatch_id, p.task_id '
                        'FROM messages m '
                        'LEFT JOIN message_dispatch_provenance p ON p.message_id = m.id '
                        'ORDER BY m.sequence DESC LIMIT ?',
                        (self._initial_limit,),
                    ).fetchall()
                    rows.reverse()
                else:
                    row = conn.execute('SELECT COALESCE(MAX(sequence), 0) FROM messages').fetchone()
                    self.last_msg_seq = int(row[0]) if row else 0
                    self.last_seq = max(self.last_seq, self.last_msg_seq)
                    rows = []
            else:
                rows = conn.execute(
                    'SELECT m.id, m.run_id, m.from_handle, m.to_handle, m.subject, m.type, '
                    'm.priority, m.payload, m.sequence, m.created_at, p.dispatch_id, p.task_id '
                    'FROM messages m '
                    'LEFT JOIN message_dispatch_provenance p ON p.message_id = m.id '
                    'WHERE m.sequence > ? ORDER BY m.sequence ASC LIMIT 50',
                    (self.last_msg_seq,),
                ).fetchall()
                self.has_more = len(rows) == 50

            for row in rows:
                ev = self._normalize_message(conn, row)
                if ev is not None:
                    events.append(ev)

            # Synthesize instant `dispatch` events for newly launched worker_dispatches.
            # First scan is a baseline (records current ids without emitting) so restarts never duplicate;
            # ids outside the top-50 window are pruned so memory stays bounded forever.
            try:
                drows = conn.execute(
                    'SELECT w.dispatch_id, w.state, w.agent_terminal_handle, w.start_options, '
                    'w.created_at, w.updated_at, d.run_id, d.task_id, d.creator_handle, '
                    't.task_title, t.display_name '
                    'FROM worker_dispatches w '
                    'LEFT JOIN dispatch_contexts d ON d.id = w.dispatch_id '
                    'LEFT JOIN tasks t ON t.id = d.task_id '
                    'ORDER BY w.updated_at DESC LIMIT 50',
                ).fetchall()
            except sqlite3.Error:
                drows = []
            self.last_dispatch_digest = hashlib.sha256(
                json.dumps(
                    [[str(r[0]), str(r[1] or ''), str(r[2] or ''), str(r[3] or ''),
                      str(r[5] or ''), str(r[6] or ''), str(r[7] or '')] for r in drows],
                    separators=(',', ':'),
                ).encode('utf-8')
            ).hexdigest()
            active_ids = {str(drow[0]) for drow in drows}
            if not self._dispatches_baselined:
                self._dispatches_baselined = True
                self._seen_dispatches = {str(drow[0]): str(drow[1] or '') for drow in drows}
            else:
                for drow in reversed(drows):
                    did, state = str(drow[0]), str(drow[1] or '')
                    prev_state = self._seen_dispatches.get(did)
                    self._seen_dispatches[did] = state
                    if prev_state is None and state in ('starting', 'ready'):
                        ev = self._normalize_dispatch(conn, drow)
                        if ev is not None:
                            events.append(ev)
                if len(self._seen_dispatches) > len(active_ids):
                    self._seen_dispatches = {k: v for k, v in self._seen_dispatches.items() if k in active_ids}
        except sqlite3.Error:
            return events
        finally:
            if close_after:
                conn.close()
        return events

    def _normalize_message(self, conn: sqlite3.Connection, row: tuple) -> dict | None:
        (msg_id, run_id, from_h, to_h, subject, raw_type, priority, payload_raw, seq_num,
         created_at, prov_dispatch_id, prov_task_id) = row
        seq_int = int(seq_num)
        if seq_int > self.last_msg_seq:
            self.last_msg_seq = seq_int
        payload = _parse_json(payload_raw)
        from_node = _attach_observed_handle(
            self.resolver.resolve(from_h, conn, run_id=run_id or '', dispatch_id=prov_dispatch_id or ''),
            from_h,
        )
        to_node = _attach_observed_handle(
            self.resolver.resolve(to_h, conn, run_id=run_id or ''),
            to_h,
        )
        summary = scrub_subject(subject)
        kind = classify_kind(raw_type, from_node, to_node, summary, payload, source='orca')
        if kind is None:
            return None
        return {
            'seq': self._next_seq(seq_int),
            'id': str(msg_id),
            'ts': _iso_utc(created_at),
            'source': 'orca',
            'kind': kind,
            'raw_type': str(raw_type or ''),
            'priority': str(priority or 'normal'),
            'replay': False,
            'from': from_node,
            'to': to_node,
            'summary': summary,
            'meta': {
                'run_id': run_id or None,
                'task_id': prov_task_id or payload.get('task_id') or None,
                'dispatch_id': prov_dispatch_id or payload.get('dispatch_id') or None,
                'outcome': payload.get('outcome'),
                'profile': payload.get('profile'),
                'msg_seq': seq_int,
            },
        }

    def _normalize_dispatch(self, conn: sqlite3.Connection, row: tuple) -> dict | None:
        (did, state, handle, start_opts, created_at, updated_at, run_id, task_id,
         creator_h, task_title, display_name) = row
        opts = _parse_json(start_opts)
        _, parent = self.resolver.resolve_creator(conn, creator_h, run_id or '')
        from_node = _attach_observed_handle(parent if parent is not None else dict(SYSTEM_NODE), creator_h)
        to_node = _attach_observed_handle(
            self.resolver.resolve(handle or f'dispatch:{did}', conn, run_id=run_id or '', dispatch_id=did),
            handle,
        )
        raw_title = str(display_name or task_title or opts.get('profile') or did)
        title = scrub_subject(_POD_TASK_TITLE.sub('', raw_title, count=1).strip() or opts.get('profile') or did)
        return {
            'seq': self._next_seq(),
            'id': f'dispatch:{did}',
            'ts': _iso_utc(updated_at or created_at),
            'source': 'orca_dispatch',
            'kind': 'dispatch',
            'raw_type': f'worker_dispatch:{state}',
            'priority': 'normal',
            'replay': False,
            'from': from_node,
            'to': to_node,
            'summary': title,
            'meta': {
                'run_id': run_id or None,
                'task_id': task_id or None,
                'dispatch_id': did,
                'outcome': None,
                'profile': opts.get('profile'),
            },
        }


class InotifyWatcher:
    """Zero-dependency Linux kernel inotify watcher integrated with asyncio (0% idle CPU)."""

    def __init__(self):
        self.fd: int = -1
        self._wds: dict[int, pathlib.Path] = {}
        self._paths: dict[pathlib.Path, int] = {}
        self._libc = None
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            libc.inotify_init1.argtypes = [ctypes.c_int]
            libc.inotify_init1.restype = ctypes.c_int
            libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
            libc.inotify_add_watch.restype = ctypes.c_int
            libc.inotify_rm_watch.argtypes = [ctypes.c_int, ctypes.c_int]
            libc.inotify_rm_watch.restype = ctypes.c_int
            fd = libc.inotify_init1(IN_NONBLOCK | IN_CLOEXEC)
            if fd >= 0:
                self.fd = fd
                self._libc = libc
        except (OSError, AttributeError):
            self.fd = -1

    @property
    def available(self) -> bool:
        return self.fd >= 0

    def add_watch(self, path: pathlib.Path, mask: int = IN_MODIFY | IN_CLOSE_WRITE | IN_MOVED_TO | IN_CREATE) -> int:
        if self.fd < 0 or self._libc is None:
            return -1
        p = pathlib.Path(path)
        wd = self._libc.inotify_add_watch(self.fd, os.fsencode(str(p)), mask)
        if wd >= 0:
            old_p = self._wds.get(wd)
            if old_p is not None and old_p != p:
                self._paths.pop(old_p, None)
            old_wd = self._paths.get(p)
            if old_wd is not None and old_wd != wd:
                self._wds.pop(old_wd, None)
                try:
                    self._libc.inotify_rm_watch(self.fd, old_wd)
                except OSError:
                    pass
            self._wds[wd] = p
            self._paths[p] = wd
        return wd

    def rm_watch(self, target: int | pathlib.Path) -> None:
        if self.fd < 0 or self._libc is None:
            return
        if isinstance(target, int):
            wd = target
            p = self._wds.pop(wd, None)
            if p is not None and self._paths.get(p) == wd:
                self._paths.pop(p, None)
        else:
            p = pathlib.Path(target)
            wd = self._paths.pop(p, None)
            if wd is None:
                return
            if self._wds.get(wd) == p:
                self._wds.pop(wd, None)
        try:
            self._libc.inotify_rm_watch(self.fd, wd)
        except OSError:
            pass

    def drain(self) -> list[tuple[pathlib.Path | None, int, str]]:
        """Non-blocking read of pending kernel inotify events."""
        if self.fd < 0:
            return []
        events = []
        while True:
            try:
                buf = os.read(self.fd, 4096)
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    break
                break
            if not buf:
                break
            offset = 0
            while offset + _INOTIFY_HEADER.size <= len(buf):
                wd, mask, _cookie, name_len = _INOTIFY_HEADER.unpack_from(buf, offset)
                offset += _INOTIFY_HEADER.size
                raw_name = buf[offset:offset + name_len].rstrip(b'\x00')
                offset += name_len
                if mask & IN_Q_OVERFLOW:
                    events.append((None, mask, ''))
                    continue
                base = self._wds.get(wd)
                if base is not None:
                    events.append((base, mask, os.fsdecode(raw_name) if raw_name else ''))
                    if mask & IN_IGNORED:
                        self._wds.pop(wd, None)
                        if self._paths.get(base) == wd:
                            self._paths.pop(base, None)
        return events

    def close(self) -> None:
        if self.fd >= 0:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = -1
            self._wds.clear()
            self._paths.clear()


def _wal_inode_token(path: pathlib.Path) -> tuple[int, int] | None:
    try:
        st_info = path.stat()
        return (st_info.st_dev, st_info.st_ino)
    except OSError:
        return None


def safe_role_error(exc: BaseException) -> str:
    """Bounded, safe role-read failure notice; never exposes protected payloads, secrets or raw paths."""
    if isinstance(exc, PermissionError):
        reason = 'permission denied'
    elif isinstance(exc, FileNotFoundError):
        reason = 'file not found'
    elif isinstance(exc, (IsADirectoryError, NotADirectoryError)):
        reason = 'invalid roles directory'
    elif isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError)):
        reason = 'malformed JSON'
    elif isinstance(exc, OSError):
        code = errno.errorcode.get(exc.errno, '') if exc.errno else ''
        reason = f'I/O error ({code})' if code else 'I/O error'
    else:
        reason = type(exc).__name__[:64] or 'error'
    return f'role records unreadable: {reason}'


def _load_role_records(base_admin: pathlib.Path, *, explicit_admin_dir: bool = False,
                       role_loader=None) -> list[dict]:
    """Read standing role records strictly so permission, I/O or malformed-JSON failures surface instead of vanishing."""
    if role_loader is not None:
        recs = role_loader()
        if not isinstance(recs, list):
            raise TypeError('role_loader returned non-list')
        return recs
    import om_admin_store as st_mod
    store = st_mod.Store(root=base_admin) if explicit_admin_dir else st_mod.Store()
    roles_dir = store.root / 'roles'
    try:
        info = roles_dir.stat()
    except FileNotFoundError:
        return []
    if not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError('roles')
    found: list[dict] = []
    for path in sorted(roles_dir.iterdir(), key=lambda p: p.name):
        if not path.name.endswith('.json'):
            continue
        try:
            row = st_mod.read_json(path)
        except FileNotFoundError:
            continue
        if not isinstance(row, dict):
            raise ValueError('malformed role record')
        if row.get('state') != 'unstarted':
            found.append(row)
    return found


def _monitoring_active(admin_dir: pathlib.Path | None = None, *, default_when_absent: bool = False) -> bool:
    """True when monitoring is active in the administrator store; stops wakes when inactive."""
    root = pathlib.Path(admin_dir) if admin_dir is not None else (c.VAR / 'admin')
    if default_when_absent and not (root / 'state.json').exists():
        return True
    try:
        import om_admin_store as st_mod
        import om_monitor as mon
        store = st_mod.Store(root=root) if admin_dir is not None else st_mod.Store()
        return mon.profile(store.state()) is not None
    except Exception:
        return False


async def run_comms_daemon(*, comms_path: pathlib.Path | None = None,
                           roster_path: pathlib.Path | None = None,
                           orca_db_path: pathlib.Path | None = None,
                           admin_dir: pathlib.Path | None = None,
                           wake_path: pathlib.Path | None = None,
                           pod_dir: pathlib.Path | None = None,
                           pod_config: pathlib.Path | None = None,
                           monitor_dir: pathlib.Path | None = None,
                           release_file: pathlib.Path | None = None,
                           release_receipt: pathlib.Path | None = None,
                           debounce_s: float = DEBOUNCE_S,
                           safety_tick_s: float = 30.0,
                           stop_event: asyncio.Event | None = None,
                           role_loader=None,
                           wake_allowed=None, log=None,
                           live_metadata_cap: int = LIVE_METADATA_CAP,
                           live_metadata_op_budget: int = LIVE_METADATA_OP_BUDGET,
                           roster_hold_s: float = ROSTER_HOLD_MAX_S,
                           pending_event_cap: int = PENDING_RING_MAX,
                           link_socket_path: pathlib.Path | None = None,
                           link_sampler=None,
                           clock=time.monotonic) -> None:
    """Lightweight resident asyncio comms tailer & input watcher (`om-comms.service`, Nice=15, MemoryMax=64M).

    Watches Orca's orchestration.db-wal, admin store inputs, Pod objective repo files and config, dev release
    stamp/receipt, and slow/quota monitor caches via kernel inotify with 75ms first-event bounded debounce.
    Seeds its comms cursor from any existing `comms.ndjson` ring on startup so restarts never duplicate events
    or collide sequence numbers. Publishes the live roster (`roster.json`) when it changes and persists a
    durable pending wake request (`wake.pending`, watched with systemd `PathExists=`) when semantic
    worker/route state or observed projection inputs change (ignoring volatile message-only traffic and
    unrelated monitor sweep state). Never runs `Monitor.project_status()`.
    """
    stop = stop_event or asyncio.Event()
    loop = asyncio.get_running_loop()
    prod_defaults = comms_path is None
    db_path = pathlib.Path(orca_db_path) if orca_db_path is not None else ORCA_DB_PATH
    wal_path = pathlib.Path(str(db_path) + '-wal')
    base_admin = pathlib.Path(admin_dir) if admin_dir is not None else (c.VAR / 'admin')
    roles_dir = base_admin / 'roles'
    ring = CommsRingWriter(comms_path or COMMS_PATH)
    roster = RosterWriter(roster_path or ring.path.with_name(ROSTER_PATH.name))
    wake_file = pathlib.Path(wake_path) if wake_path is not None else ring.path.with_name(wake.WAKE_PENDING_NAME)
    resolver = NodeResolver()
    db_pin = _DbInodePin()
    tailer = CommsTailer(
        db_path, resolver=resolver, ring_path=ring.path,
        live_metadata_cap=live_metadata_cap,
        live_metadata_op_budget=live_metadata_op_budget,
        db_pin=db_pin,
    )
    _log = log or (lambda line: print('om-comms: ' + line, file=sys.stderr, flush=True))
    link_server = None
    if link_socket_path is not None or link_sampler is not None or prod_defaults:
        try:
            from om_work import link_latency
            sock_path = (
                pathlib.Path(link_socket_path)
                if link_socket_path is not None
                else (link_latency.LINK_SOCKET_PATH if prod_defaults else ring.path.with_name(link_latency.LINK_SOCKET_PATH.name))
            )
            link_server = link_latency.LinkLatencyServer(
                sock_path,
                sampler=link_sampler,
                owner=c.OWNER,
                group=c.OWNER,
                log=_log,
            )
        except Exception as error:
            _log('link-latency init skipped (' + type(error).__name__ + ')')
            link_server = None
    roles_error: list[str | None] = [None]
    logged_roles_error: list[str | None] = [None]

    input_watcher = wake.ProjectionInputWatcher(
        admin_dir=pathlib.Path(admin_dir) if admin_dir is not None else ((c.VAR / 'admin') if prod_defaults else None),
        pod_dir=pathlib.Path(pod_dir) if pod_dir is not None else ((c.HOME / '.local/state/pod') if prod_defaults else None),
        pod_config=pathlib.Path(pod_config) if pod_config is not None else ((c.HOME / '.config/pod/config.yaml') if prod_defaults else None),
        monitor_dir=pathlib.Path(monitor_dir) if monitor_dir is not None else ((c.VAR / 'monitor') if prod_defaults else None),
        release_file=pathlib.Path(release_file) if release_file is not None else ((c.INSTALLED / c.RELEASE_FILE) if prod_defaults else None),
        release_receipt=pathlib.Path(release_receipt) if release_receipt is not None else ((c.VAR / 'release-update-status.json') if prod_defaults else None),
    )

    def _can_wake() -> bool:
        if wake_allowed is not None:
            return bool(wake_allowed())
        if prod_defaults:
            return _monitoring_active(None, default_when_absent=False)
        if admin_dir is not None:
            return _monitoring_active(base_admin, default_when_absent=True)
        return True

    wake_debounce: list = [None]
    pending_wake_reasons: set[str] = set()
    wake_debounce_s = min(0.25, max(0.01, float(debounce_s)))
    wake_retry_delay = wake_debounce_s
    bulk_wake_tags = {'pod', 'pod-objectives', 'admin:ops', 'orca-roster'}
    bulk_wake_gap_s = 35.0
    bulk_wake_after = float('-inf')
    bulk_wake_held = False

    def _flush_wake():
        nonlocal wake_retry_delay, bulk_wake_after, bulk_wake_held
        wake_debounce[0] = None
        if stop.is_set() or not pending_wake_reasons or not _can_wake():
            pending_wake_reasons.clear()
            wake_retry_delay = wake_debounce_s
            bulk_wake_held = False
            return
        if bulk_wake_held:
            remaining = bulk_wake_after - clock()
            if remaining > 0:
                # asyncio can run a timer slightly before its deadline.
                wake_debounce[0] = loop.call_later(remaining, _flush_wake)
                return
            bulk_wake_held = False
        reasons = sorted(pending_wake_reasons)
        if wake.request_wake(wake_file, reason=','.join(reasons)):
            bulk_wake_after = clock() + bulk_wake_gap_s
            pending_wake_reasons.difference_update(reasons)
            wake_retry_delay = wake_debounce_s
        elif not stop.is_set() and wake_debounce[0] is None:
            wake_debounce[0] = loop.call_later(wake_retry_delay, _flush_wake)
            wake_retry_delay = min(5.0, wake_retry_delay * 2.0)

    def _schedule_wake(reason: str):
        nonlocal bulk_wake_held
        if stop.is_set():
            return
        tags = set(reason.split(',')) if reason else set()
        pending_wake_reasons.update(tags)
        bulk_only = bool(tags) and tags <= bulk_wake_tags
        # An incomplete roster can carry the same tag as a healthy publication.
        if 'orca-roster' in tags and tailer.last_roster_meta.get('status') != 'ok':
            bulk_only = False
        remaining = bulk_wake_after - clock()
        if wake_debounce[0] is not None:
            if not bulk_wake_held or bulk_only:
                return
            # A mixed or nonbulk arrival can bring a held write forward once.
            bulk_wake_held = False
            if remaining <= wake_debounce_s:
                return
            wake_debounce[0].cancel()
        bulk_wake_held = bulk_only and remaining > 0
        delay = remaining if bulk_wake_held else wake_debounce_s
        wake_debounce[0] = loop.call_later(delay, _flush_wake)

    def _db_identity() -> list[int] | None:
        tok = _reg_file_identity(db_path)
        return [tok[0], tok[1]] if tok is not None else None

    roster_state_file = wake.roster_state_path(roster.path)

    def _read_companion_db_id() -> list[int] | None:
        raw, err = wake._read_bounded_bytes(roster_state_file, wake.ROSTER_STATE_MAX_BYTES)
        if err is not None or raw is None:
            return None
        try:
            doc = wake._loads_unique_json(raw)
        except ValueError:
            return None
        if not isinstance(doc, dict) or doc.get('status') != 'ok':
            return None
        if not wake.producer_is_alive(doc.get('producer')):
            return None
        db_id = doc.get('db_identity')
        if isinstance(db_id, list) and len(db_id) == 2 and all(type(x) is int for x in db_id):
            return db_id
        return None

    daemon_producer: list[dict | None] = [wake.current_producer_identity()]
    initial_roster = read_roster(roster.path)
    had_valid_roster = [initial_roster is not None]
    last_working_db_id: list[list[int] | None] = [None]
    last_state_written: list[tuple | None] = [None]
    last_state_written_at: list[float | None] = [None]
    pending_restore_wake: list[bool] = [False]
    roster_retry_handle: list = [None]
    roster_retry_base_s = min(0.25, max(0.02, float(debounce_s)))
    hold_max_s = max(0.0, float(roster_hold_s))
    roster_retry_max_s = min(2.0, max(roster_retry_base_s, hold_max_s if hold_max_s >= 0.05 else 0.5))
    roster_retry_delay: list[float] = [roster_retry_base_s]
    hold_deadline: list[float | None] = [None]
    hold_expired: list[bool] = [False]
    hold_expiry_logged: list[bool] = [False]
    hold_timer_handle: list = [None]
    ring_retry_handle: list = [None]
    ring_retry_base_s = min(0.25, max(0.02, float(debounce_s)))
    ring_retry_delay: list[float] = [ring_retry_base_s]
    roster_ready: list[bool] = [False]
    pending_ring_maintenance: list[bool] = [False]
    pending_ring_events = PendingEventBuffer(max_events=pending_event_cap)
    ensure_roster_watch: list = [lambda: None]
    schedule_comms_ref: list = [lambda: None]
    _UNAVAILABLE_SENTINEL = '__unavailable__'
    init_comp_db = _read_companion_db_id()
    if init_comp_db is not None:
        db_pin.commit_claimed((init_comp_db[0], init_comp_db[1]))
    if initial_roster is not None:
        init_agents = initial_roster['agents']
        init_trunc = wake.roster_dispatch_count(init_agents) >= ROSTER_MAX
        init_db = _db_identity()
        comp_db = init_comp_db
        if init_db is not None and comp_db == init_db:
            last_working_db_id[0] = list(init_db)
        if init_trunc or init_db is None or comp_db != init_db:
            last_semantic: list[str | None] = [None]
        else:
            last_semantic = [f'{wake.semantic_roster_digest(init_agents)}|db:{init_db}']
    else:
        last_semantic = [None]

    def _run_ring_retry():
        ring_retry_handle[0] = None
        if not stop.is_set() and roster_ready[0]:
            _flush_pending_events()

    def _schedule_ring_retry():
        if stop.is_set() or ring_retry_handle[0] is not None:
            return
        delay = ring_retry_delay[0]
        ring_retry_delay[0] = min(5.0, delay * 2.0)
        ring_retry_handle[0] = loop.call_later(delay, _run_ring_retry)

    def _clear_ring_retry():
        ring_retry_delay[0] = ring_retry_base_s
        if ring_retry_handle[0] is not None:
            ring_retry_handle[0].cancel()
            ring_retry_handle[0] = None

    def _flush_pending_events() -> bool:
        if not pending_ring_events:
            if pending_ring_maintenance[0]:
                try:
                    ring.ensure_maintenance()
                except Exception as error:
                    _log('ring maintenance failed (' + type(error).__name__ + ')')
                    _schedule_ring_retry()
                    return False
                pending_ring_maintenance[0] = False
            _clear_ring_retry()
            return True
        batch = pending_ring_events.snapshot()
        try:
            ring.append_many(batch)
        except CommsRingPostAppendError as error:
            committed = min(len(batch), max(0, int(error.appended)))
            pending_ring_events.ack(committed)
            pending_ring_maintenance[0] = True
            _log('ring post-append maintenance failed (' + type(error.cause).__name__ + ')')
            _schedule_ring_retry()
            return False
        except OSError as error:
            committed_seq = ring.last_committed_seq()
            dropped = pending_ring_events.ack_through_seq(committed_seq) if committed_seq is not None else 0
            if dropped:
                pending_ring_maintenance[0] = True
            _log('ring append failed (' + type(error).__name__ + ')')
            _schedule_ring_retry()
            return False
        pending_ring_events.ack(len(batch))
        pending_ring_maintenance[0] = False
        _clear_ring_retry()
        return True

    def _cancel_hold_timer():
        if hold_timer_handle[0] is not None:
            hold_timer_handle[0].cancel()
            hold_timer_handle[0] = None

    def _clear_hold():
        hold_deadline[0] = None
        hold_expired[0] = False
        hold_expiry_logged[0] = False
        _cancel_hold_timer()

    def _on_hold_expired():
        hold_timer_handle[0] = None
        if stop.is_set():
            return
        if hold_deadline[0] is not None and clock() >= hold_deadline[0]:
            hold_expired[0] = True
        _publish_roster()

    def _hold_active() -> bool:
        """True while a transient roster hold is still inside its monotonic time cap."""
        if hold_expired[0]:
            return False
        now_m = clock()
        if hold_deadline[0] is None:
            if hold_max_s <= 0.0:
                hold_expired[0] = True
                return False
            hold_deadline[0] = now_m + hold_max_s
        remaining = hold_deadline[0] - now_m
        if remaining <= 0.0:
            hold_expired[0] = True
            _cancel_hold_timer()
            return False
        if not stop.is_set() and hold_timer_handle[0] is None:
            hold_timer_handle[0] = loop.call_later(remaining, _on_hold_expired)
        return True

    def _run_roster_retry():
        roster_retry_handle[0] = None
        if not stop.is_set():
            _publish_roster()

    def _schedule_roster_retry():
        if stop.is_set() or roster_retry_handle[0] is not None:
            return
        delay = roster_retry_delay[0]
        roster_retry_delay[0] = min(roster_retry_max_s, delay * 2.0)
        if hold_deadline[0] is not None and not hold_expired[0]:
            rem = max(0.0, hold_deadline[0] - clock())
            delay = min(delay, rem)
        roster_retry_handle[0] = loop.call_later(delay, _run_roster_retry)

    def _clear_roster_retry():
        roster_retry_delay[0] = roster_retry_base_s
        if roster_retry_handle[0] is not None:
            roster_retry_handle[0].cancel()
            roster_retry_handle[0] = None

    def _refresh_roles():
        try:
            recs = _load_role_records(base_admin, explicit_admin_dir=admin_dir is not None, role_loader=role_loader)
            resolver.load_roles(recs)
        except Exception as exc:
            err = safe_role_error(exc)
            roles_error[0] = err
            if logged_roles_error[0] != err:
                logged_roles_error[0] = err
                _log(err)
            _publish_roster()
            return
        if roles_error[0] is not None:
            roles_error[0] = None
            if logged_roles_error[0] is not None:
                logged_roles_error[0] = None
                _log('role records recovered')
        _publish_roster()

    def _poll_comms():
        events = tailer.poll()
        if events:
            dropped = pending_ring_events.extend(events)
            if dropped:
                _log(f'pending ring buffer overflow: dropped {dropped} oldest event(s) '
                     f'(total dropped={pending_ring_events.dropped_count}, cap={pending_ring_events.max_events})')
        _publish_roster()
        if tailer.has_more and not stop.is_set():
            schedule_comms_ref[0]()

    def _write_roster_state(**state) -> bool:
        try:
            roster_state_file.unlink(missing_ok=True)
        except OSError as error:
            _log('roster companion removal failed (' + type(error).__name__ + ')')
            return False
        return wake.write_roster_state(roster.path, **state)

    def _wake_roster_unavailable():
        if last_semantic[0] != _UNAVAILABLE_SENTINEL:
            last_semantic[0] = _UNAVAILABLE_SENTINEL
            _schedule_wake('orca-roster-unavailable')

    def _mark_roster_unavailable() -> bool:
        state_key = ('unavailable', None, 'unavailable', None)
        if last_state_written[0] != state_key or not roster_state_file.is_file():
            if not _write_roster_state(status='unavailable', metadata_status='unavailable'):
                if not roster_state_file.exists():
                    _wake_roster_unavailable()
                return False
            last_state_written[0] = state_key
            ensure_roster_watch[0]()
        _wake_roster_unavailable()
        return True

    def _publish_roster() -> bool:
        agents = tailer.roster()
        meta = tailer.last_roster_meta
        db_id = meta.get('db_identity') if isinstance(meta, dict) else None
        valid_db_id = isinstance(db_id, list) and len(db_id) == 2 and all(type(x) is int for x in db_id)
        if agents is not None and tailer._fixed_conn is None and not valid_db_id:
            agents = None
            meta = {'status': 'unavailable', 'source': 'db-replaced'}

        if agents is None:
            source_tag = meta.get('source') if isinstance(meta, dict) else None
            is_db_replaced = source_tag == 'db-replaced'
            cur_db_id = _db_identity()
            is_transient_same_db = (
                had_valid_roster[0]
                and last_working_db_id[0] is not None
                and cur_db_id is not None
                and cur_db_id == last_working_db_id[0]
                and source_tag != 'schema-unavailable'
            )
            hold_pending = is_db_replaced or is_transient_same_db
            still_holding = hold_pending and _hold_active()
            state_written = True
            if had_valid_roster[0] or roster.path.exists() or db_path.exists():
                state_written = _mark_roster_unavailable()
            if state_written:
                if cur_db_id is None or is_db_replaced or not is_transient_same_db:
                    db_pin.close()
                else:
                    db_pin.clear_claim()
            elif not roster_state_file.is_file():
                db_pin.close()
            if not state_written:
                _schedule_roster_retry()
                if still_holding or (not hold_pending and _hold_active()):
                    roster_ready[0] = False
                    return False
                if not hold_expiry_logged[0]:
                    hold_expiry_logged[0] = True
                    _log(f'transient roster hold expired after {hold_max_s:.2f}s (unavailable companion write failed); '
                         f'flushing {len(pending_ring_events)} pending event(s)')
                roster_ready[0] = True
                _flush_pending_events()
                return False
            if hold_pending:
                _schedule_roster_retry()
                if still_holding:
                    roster_ready[0] = False
                    return False
                if not hold_expiry_logged[0]:
                    hold_expiry_logged[0] = True
                    _log(f'transient roster hold expired after {hold_max_s:.2f}s; '
                         f'roster unavailable, flushing {len(pending_ring_events)} pending event(s)')
                roster_ready[0] = True
                _flush_pending_events()
                return False
            _clear_hold()
            _clear_roster_retry()
            roster_ready[0] = True
            _flush_pending_events()
            return True

        had_companion = roster_state_file.is_file()
        if had_valid_roster[0] and (not roster.path.is_file() or not had_companion):
            pending_restore_wake[0] = True
        # a new or changed dispatch, or a failed tab whose backoff ran out: never on every WAL change; while a run
        # is in flight nothing is asked (it would be skipped anyway)
        try:
            changed = (roster.publish(agents, roles_error=roles_error[0])
                       if roles_error[0] is not None else roster.publish(agents))
        except OSError as error:
            _log('roster publish failed (' + type(error).__name__ + ')')
            if had_companion or roster_state_file.is_file():
                if _mark_roster_unavailable():
                    db_pin.clear_claim()
            if not roster_state_file.is_file():
                db_pin.close()
            still_holding = _hold_active()
            _schedule_roster_retry()
            if still_holding:
                roster_ready[0] = False
                return False
            if not hold_expiry_logged[0]:
                hold_expiry_logged[0] = True
                _log(f'roster publish hold expired after {hold_max_s:.2f}s; '
                     f'flushing {len(pending_ring_events)} pending event(s)')
            roster_ready[0] = True
            _flush_pending_events()
            return False
        had_valid_roster[0] = True
        if valid_db_id:
            last_working_db_id[0] = list(db_id)
        meta_status = str(meta.get('status') or 'ok')
        raw_meta_token = meta.get('token') if meta.get('authoritative') is True else None
        meta_token = raw_meta_token if wake._valid_metadata_token(raw_meta_token) else None
        db_gen = meta.get('db_generation') if isinstance(meta, dict) else None
        dispatch_proofs = meta.get('dispatch_proofs') if isinstance(meta, dict) and isinstance(meta.get('dispatch_proofs'), dict) else {}
        db_gen_key = (
            (tuple(db_gen['db']), tuple(db_gen['wal']) if db_gen['wal'] is not None else None)
            if wake._valid_db_generation(db_gen) else None
        )
        if db_gen_key is not None:
            roster_sha256, roster_stat = roster.current_file_binding()
            state_proofs = dispatch_proofs
        else:
            roster_sha256, roster_stat = None, None
            state_proofs = None
        if daemon_producer[0] is None:
            daemon_producer[0] = wake.current_producer_identity()
        producer_key = (
            (daemon_producer[0]['boot_id'], daemon_producer[0]['pid'], daemon_producer[0]['start_ticks'])
            if wake._valid_producer_identity(daemon_producer[0]) else None
        )
        proofs_key = tuple(sorted(state_proofs.items())) if state_proofs is not None else None
        state_key = (
            'ok', tuple(db_id) if valid_db_id else None, db_gen_key, meta_status, meta_token,
            roster_sha256, tuple(roster_stat) if roster_stat is not None else None, proofs_key,
            producer_key,
        )
        now_m = clock()
        state_stale = last_state_written_at[0] is None or (now_m - last_state_written_at[0]) >= 60.0
        if last_state_written[0] != state_key or state_stale or not roster_state_file.is_file():
            if not _write_roster_state(
                status='ok', db_identity=db_id if valid_db_id else None,
                db_generation=db_gen if db_gen_key is not None else None,
                metadata_status=meta_status, metadata_token=meta_token,
                roster_sha256=roster_sha256, roster_stat=roster_stat,
                dispatch_proofs=state_proofs,
                producer=daemon_producer[0],
            ):
                if not roster_state_file.is_file():
                    db_pin.close()
                    _wake_roster_unavailable()
                still_holding = _hold_active()
                _schedule_roster_retry()
                if still_holding:
                    roster_ready[0] = False
                    return False
                if not hold_expiry_logged[0]:
                    hold_expiry_logged[0] = True
                    _log(f'roster companion hold expired after {hold_max_s:.2f}s; '
                         f'flushing {len(pending_ring_events)} pending event(s)')
                roster_ready[0] = True
                _flush_pending_events()
                return False
            last_state_written[0] = state_key
            last_state_written_at[0] = now_m
        db_pin.commit_claimed((db_id[0], db_id[1]) if valid_db_id else None)
        ensure_roster_watch[0]()
        _clear_hold()
        if (valid_db_id and _db_identity() != db_id) or (db_gen_key is not None and wake.db_generation(db_path) != db_gen):
            _schedule_roster_retry()
        else:
            _clear_roster_retry()
        roster_ready[0] = True
        _flush_pending_events()
        sem = wake.semantic_roster_digest(agents)
        truncated = wake.roster_dispatch_count(agents) >= ROSTER_MAX
        if truncated:
            meta_tok = meta.get('token')
            if isinstance(meta_tok, str) and meta_tok:
                sem_token = f'trunc:{sem}|{meta_tok}|db:{db_id}'
            else:
                sem_token = f'unknown:{sem}|db:{db_id}'
        else:
            sem_token = f'{sem}|db:{db_id}'
        if sem_token != last_semantic[0] or pending_restore_wake[0]:
            last_semantic[0] = sem_token
            pending_restore_wake[0] = False
            _schedule_wake('orca-roster')
        return True

    watcher: InotifyWatcher | None = None
    debounce_handle: list = [None]
    role_debounce: list = [None]
    role_debounce_s = min(0.25, max(0.01, float(debounce_s) * 3))
    # SQLite can open the WAL writable even for a query-only connection. Its
    # close emits IN_CLOSE_WRITE without a write and would retrigger our poll.
    wal_mask = (IN_MODIFY | IN_MOVED_FROM | IN_MOVED_TO | IN_CREATE
                | IN_DELETE | IN_DELETE_SELF | IN_MOVE_SELF)

    def _run_scheduled_comms():
        debounce_handle[0] = None
        if not stop.is_set():
            _poll_comms()

    def _schedule_comms():
        if debounce_handle[0] is None:
            debounce_handle[0] = loop.call_later(debounce_s, _run_scheduled_comms)

    schedule_comms_ref[0] = _schedule_comms

    def _run_scheduled_roles():
        role_debounce[0] = None
        if not stop.is_set():
            _refresh_roles()

    def _schedule_roles():
        if role_debounce[0] is None:
            role_debounce[0] = loop.call_later(role_debounce_s, _run_scheduled_roles)

    roster_dir = roster.path.parent
    roster_watch_mask = IN_DELETE | IN_MOVED_FROM | IN_DELETE_SELF | IN_MOVE_SELF
    roster_restore_handle: list = [None]
    roster_dir_ino: list[tuple[int, int] | None] = [None]

    def _run_scheduled_roster():
        roster_restore_handle[0] = None
        if not stop.is_set():
            _publish_roster()

    def _schedule_roster():
        if roster_restore_handle[0] is None:
            roster_restore_handle[0] = loop.call_later(debounce_s, _run_scheduled_roster)

    def _add_watches():
        if not watcher.available:
            return
        broader: set[pathlib.Path] = set()
        for p in (db_path.parent, wal_path, db_path):
            if p.exists():
                watcher.add_watch(p, mask=wal_mask)
                broader.add(p)
        if input_watcher.admin_dir is None:
            for p in (base_admin, roles_dir):
                if p.exists():
                    watcher.add_watch(p, mask=wal_mask | IN_CLOSE_WRITE)
                    broader.add(p)
        input_watcher.sync_watches(watcher)
        for p in (
            input_watcher.admin_dir,
            input_watcher.pod_dir,
            input_watcher.pod_objectives_dir,
            input_watcher.monitor_dir,
            input_watcher.pod_config.parent if input_watcher.pod_config is not None else None,
            input_watcher.release_file.parent if input_watcher.release_file is not None else None,
            input_watcher.release_receipt.parent if input_watcher.release_receipt is not None else None,
            input_watcher._release_grandparent,
        ):
            if p is not None:
                broader.add(p)
        broader.update(input_watcher._admin_subdirs.keys())
        broader.update(input_watcher._pod_repo_dirs)
        broader.update(input_watcher._ancestor_waits.keys())
        if roster_dir.is_dir():
            if roster_dir not in broader:
                wd = watcher.add_watch(roster_dir, mask=roster_watch_mask)
                roster_dir_ino[0] = _wal_inode_token(roster_dir) if wd >= 0 else None
            else:
                roster_dir_ino[0] = _wal_inode_token(roster_dir)
        else:
            roster_dir_ino[0] = None

    def _ensure_roster_watch():
        if watcher is None or not watcher.available or not roster_dir.is_dir():
            return
        cur_ino = _wal_inode_token(roster_dir)
        if roster_dir not in watcher._paths or cur_ino != roster_dir_ino[0]:
            _add_watches()

    def _on_inotify():
        evs = watcher.drain()
        wal_hit = False
        rearm = False
        role_hit = False
        roster_hit = False
        for base, mask, name in evs:
            if mask & IN_Q_OVERFLOW or base is None:
                wal_hit = True
                role_hit = True
                roster_hit = True
                rearm = True
                continue
            if base == roster_dir:
                if mask & (IN_DELETE_SELF | IN_MOVE_SELF | IN_IGNORED):
                    watcher.rm_watch(roster_dir)
                    roster_dir_ino[0] = None
                    roster_hit = True
                    rearm = True
                elif name in (roster.path.name, roster_state_file.name) and (mask & (IN_DELETE | IN_MOVED_FROM)):
                    roster_hit = True
            if base == db_path.parent:
                if name in (db_path.name, wal_path.name) and mask & wal_mask:
                    wal_hit = True
                    if mask & (IN_CREATE | IN_MOVED_TO | IN_DELETE | IN_MOVED_FROM):
                        rearm = True
            elif base in (wal_path, db_path):
                # Another input watch can share a path and request close events.
                if mask & (wal_mask | IN_IGNORED):
                    wal_hit = True
                if mask & (IN_DELETE_SELF | IN_MOVE_SELF | IN_IGNORED):
                    if mask & IN_MOVE_SELF:
                        watcher.rm_watch(base)
                    rearm = True
            elif input_watcher.admin_dir is None:
                if base == roles_dir:
                    role_hit = True
                    if mask & (IN_DELETE_SELF | IN_MOVE_SELF | IN_IGNORED):
                        if mask & IN_MOVE_SELF:
                            watcher.rm_watch(base)
                        rearm = True
                elif base == base_admin:
                    role_hit = True
                    if name == roles_dir.name and (mask & (IN_CREATE | IN_MOVED_TO)):
                        rearm = True
        routed = input_watcher.handle_events(evs)
        if routed['rearm']:
            rearm = True
        if routed['roles']:
            role_hit = True
        if rearm:
            _add_watches()
        if role_hit:
            _schedule_roles()
        if wal_hit:
            _schedule_comms()
        elif roster_hit and roster_retry_handle[0] is None and (
                not roster.path.is_file() or not roster_state_file.is_file()):
            _schedule_roster()
        if routed['wake']:
            _schedule_wake(','.join(sorted(routed['reasons'])) or 'input')

    try:
        if link_server is not None:
            try:
                await link_server.start()
            except Exception as error:
                _log('link-latency server unavailable (' + type(error).__name__ + ')')
                link_server = None
        _refresh_roles()
        _poll_comms()
        watcher = InotifyWatcher()
        ensure_roster_watch[0] = _ensure_roster_watch
        _add_watches()
        if watcher.available:
            loop.add_reader(watcher.fd, _on_inotify)

        last_wal_ino = _wal_inode_token(wal_path)
        last_db_ino = _wal_inode_token(db_path)
        last_wal_stat = proj._stat_token(wal_path)
        last_db_stat = proj._stat_token(db_path)
        while not stop.is_set():
            # When kernel inotify is active, wait with a slow safety check for rotated/recreated WALs
            # and role record refreshes; fall back to FALLBACK_POLL_S only when inotify is unavailable.
            wait_s = safety_tick_s if watcher.available and db_path.parent.exists() else FALLBACK_POLL_S
            try:
                await asyncio.wait_for(stop.wait(), timeout=wait_s)
                break
            except TimeoutError:
                pass
            _refresh_roles()
            if not watcher.available:
                cur_stat = proj._stat_token(wal_path)
                cur_db_stat = proj._stat_token(db_path)
                if cur_stat != last_wal_stat or cur_db_stat != last_db_stat:
                    last_wal_stat = cur_stat
                    last_db_stat = cur_db_stat
                    _poll_comms()
            else:
                _add_watches()
                cur_ino = _wal_inode_token(wal_path)
                cur_db_ino = _wal_inode_token(db_path)
                if cur_ino != last_wal_ino or cur_db_ino != last_db_ino:
                    last_wal_ino = cur_ino
                    last_db_ino = cur_db_ino
                    _add_watches()
                    _poll_comms()
    finally:
        if link_server is not None:
            try:
                await link_server.close()
            except Exception:
                pass
        for h in (debounce_handle[0], role_debounce[0], wake_debounce[0],
                  roster_retry_handle[0], hold_timer_handle[0], ring_retry_handle[0], roster_restore_handle[0]):
            if h is not None:
                h.cancel()
        if watcher is not None and watcher.available:
            try:
                loop.remove_reader(watcher.fd)
            except Exception:
                pass
            watcher.close()
        if had_valid_roster[0] or roster.path.exists() or roster_state_file.is_file() or db_pin.has_open_fd():
            try:
                wake.write_roster_state(
                    roster.path, status='unavailable', metadata_status='unavailable',
                )
            except Exception:
                pass
        db_pin.close()
