"""Lean role lifecycle & persistence for standing seats (R4, FB-9).

Replaces bloated ``om_roles.py`` (6,312 LOC), ``om_role_records.py`` (986 LOC),
and ``om_admin_fam_roles.py`` (556 LOC) with one clean, idempotent module
supporting Claude, Codex, and Antigravity seats while carrying forward all
Wave-2 / FB-9 invariants:

  - FF-2: Director <=2 KB state-card PreCompact/SessionStart hooks
  - HQ-2: Per-role MCP allow/deny flags (Director, Lead, non-+mcp profiles)
  - AGY display reader (`read_antigravity_display`) + Claude/Codex display readers
  - FB-17: `om_orca_names` sidebar naming on start/resume/switch/park
  - On-disk compatibility with existing `<store>/roles/*.json` records
"""
from __future__ import annotations

import argparse
import contextlib
import copy
from dataclasses import dataclass
import fcntl
import hashlib
import json
import logging
import math
import os
import pathlib
import re
import secrets
import shlex
import sqlite3
import stat
import subprocess
import sys
import time
import uuid

import om_admin_store as st
import om_agents
import om_core as c

SCHEMA = 'ce-role/v1'
ROLES = ('director', 'lead')
ACTIVE_ROLES = ('director', 'lead')
CHOICE_ROLES = ('director', 'lead')
STATES = ('unstarted', 'reserved', 'starting', 'running', 'parked', 'retired', 'unknown')
ACTIONS = ('start', 'status', 'park', 'resume', 'reconcile', 'retire', 'reestablish', 'switch', 'bring-back', 'restart')
DIRECTOR_BRANCH = 'os/director'
ROLE_NATIVE_TIMEOUT_SECONDS = 120
DIRECTOR_ACTOR_READ_SECONDS = 4.0
SWITCH_TARGET_SECONDS = 180
FOOTER_CONFIRM_SECONDS = 0.25
FRESH_SECONDS = 300
STATUSLINE_REFRESH_SECONDS = 10
LEGACY_STATUSLINE_REFRESH_SECONDS = 1
STATUSLINE_INTERVALS = (STATUSLINE_REFRESH_SECONDS, LEGACY_STATUSLINE_REFRESH_SECONDS)
FOOTER_EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max')
FOOTER_ITEMS = ('model-with-reasoning', 'session-id', 'five-hour-limit', 'weekly-limit')
FOOTER_CONTRACT_VERSIONS = frozenset({'1.4.251', '1.4.258', '1.4.261', '1.4.262', '1.4.263', '1.4.264'})
OPTION_KEYS = ('model', 'effort', 'agent')
LEAD_AGENT_REFUSAL = 'Repository leads use Claude. Choose a Claude model and effort.'
MODEL_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,99}\Z')
HANDOFF_NAME = re.compile(r'HANDOFF-\d{8}-\d{4}\.md\Z')
HANDLE = re.compile(r'term_[A-Za-z0-9-]{1,96}\Z')
ROLE_LAUNCH_NONCE = 'OM_ROLE_LAUNCH_NONCE'
RUN = re.compile(r'run_[A-Za-z0-9-]{1,96}\Z')
UUID_RE = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z', re.I)
SESSION = UUID_RE
HERMES_SESSION = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z')
NONCE_RE = re.compile(r'[0-9a-f]{32}\Z')
CODEX_SESSIONS = c.HOME / '.config/orca/codex-runtime-home/home/sessions'
CLAUDE_STATUS_DIR = c.HOME / '.cache/om/claude-status'
OWNER_ADMITTED = ('owner', 'owner-card')
SUPERSEDABLE = frozenset({'dev.roles.start', 'dev.roles.resume', 'dev.roles.reestablish', 'dev.roles.switch', 'dev.roles.park', 'dev.roles.park_idle'})
WITNESSES = frozenset({'dev.roles.start', 'dev.roles.resume', 'dev.roles.reestablish', 'dev.roles.status', 'dev.roles.reconcile', 'dev.roles.park', 'dev.roles.park_idle'})
REPORT_TEXT = {'route_mismatch': '{subject} is not on its fixed route ({route}).'}

ROUTES = {
    'director': {'agent': 'claude', 'model': 'claude-opus-5-6', 'effort': 'medium'},
    'lead': {'agent': 'claude', 'model': 'claude-opus-5-6', 'effort': 'medium'},
}
SMALL_REPO_LEAD_ROUTE = {'agent': 'claude', 'model': 'claude-sonnet-5-6', 'effort': 'medium'}
COORDINATOR_DEFAULT_ROUTES = (
    {'agent': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'medium'},
    {'agent': 'codex', 'model': 'gpt-6.3-astra', 'effort': 'medium'},
    {'agent': 'claude', 'model': 'claude-opus-5-6', 'effort': 'medium'},
)
COORDINATOR_ROUTES_BY_TIER = {
    'standard': COORDINATOR_DEFAULT_ROUTES,
    'complex': (
        {'agent': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'high'},
        {'agent': 'codex', 'model': 'gpt-6.3-astra', 'effort': 'high'},
        {'agent': 'claude', 'model': 'claude-opus-5-6', 'effort': 'high'},
    ),
}
# Steps that older records still name. They stay readable; a resume picks a current step of the same tier.
NAMED_STANDARD_SOL_ROUTE = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium'}
RETIRED_COORDINATOR_ROUTES_BY_TIER = {
    'standard': (
        NAMED_STANDARD_SOL_ROUTE,
        {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'medium'},
    ),
    'complex': (
        {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high'},
        {'agent': 'codex', 'model': 'gpt-6.3-astra', 'effort': 'medium'},
        {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'high'},
    ),
}
COORDINATOR_COMPLEX_LABEL = 'deep'


def is_named_standard_sol(route):
    """Return True when `route` is the legacy Standard Sol Medium step kept usable by name (#393)."""
    return isinstance(route, dict) and dict(route) == NAMED_STANDARD_SOL_ROUTE


def coordinator_route_tiers(route, *, recorded=False):
    """Return every tier that names `route`; recorded lookups put retired tiers first so legacy Astra medium stays Complex."""
    tables = ((RETIRED_COORDINATOR_ROUTES_BY_TIER, COORDINATOR_ROUTES_BY_TIER)
              if recorded else (COORDINATOR_ROUTES_BY_TIER,))
    return tuple(dict.fromkeys(tier for table in tables for tier, chain in table.items() if route in chain))


def coordinator_route_tier(route, *, recorded=False):
    """Classify an eligible launch route, including the retired steps when reading an older record."""
    tiers = coordinator_route_tiers(route, recorded=recorded)
    return tiers[0] if tiers else None


def coordinator_issue_tier(issue):
    labels = issue.get('labels') if isinstance(issue, dict) else None
    if not isinstance(labels, (list, tuple)):
        return None
    names = [label.get('name') if isinstance(label, dict) else label for label in labels]
    if any(not isinstance(name, str) or not name for name in names):
        return None
    return 'complex' if COORDINATOR_COMPLEX_LABEL in names else 'standard'


ANALYST_DEFAULT_ROUTE = {'agent': 'claude', 'model': 'claude-opus-5-6', 'effort': 'high'}
ANALYST_FALLBACK_ROUTE = {'agent': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'high'}
ANALYST_DEFAULT_ROUTES = (ANALYST_DEFAULT_ROUTE, ANALYST_FALLBACK_ROUTE,
                          {'agent': 'codex', 'model': 'gpt-6.3-astra', 'effort': 'high'})
OPUS_LEAD_REPOS = frozenset({'os', 'pod'})
# PES #874 (SEAL #872, D9): 330k Claude Code auto-compact window targets compaction near 300k tokens
# (today's ~400k window compacts near 366k) for Director, os lead, and pod lead only.
CLAUDE_AUTOCOMPACT_WINDOW = '330k'
CLAUDE_AUTOCOMPACT_LEAD_REPOS = frozenset({'os', 'pod'})
SUPPORTED_AGENTS = ('claude', 'codex', 'antigravity')

# Prompt-Cache Prefix Stability (Win #3): keep static system/role/tool prefixes immutable mid-session;
# append dynamic state cards (FF-2) and rule diffs strictly at the tail.
PROMPT_CACHE_PREFIX_RULE = (
    'Keep static system, role, and tool prefixes immutable mid-session; '
    'append dynamic state cards and rule diffs only at the tail.'
)

# HQ-2 / FA-5: OM-launched seats only. Pod owns its workers' profile scopes.
ROLE_DENIED_MCP_SERVERS = ('om-browser',)
EMPTY_CLAUDE_MCP_CONFIG = '{"mcpServers":{}}'
ROLE_BROWSER_POLICY = {
    'director': {'servers': {},
                 'claude_fences': ('--strict-mcp-config', '--settings')},
    'lead': {'servers': {}, 'claude_fences': ('--strict-mcp-config', '--settings')},
    'coordinator': {'servers': {}, 'claude_fences': ('--strict-mcp-config', '--settings')},
    'analyst': {'servers': {}, 'claude_fences': ('--settings',)},
    'hermes': {'servers': {'om-browser': ('full', None)}, 'claude_fences': ()},
    'owner': {'servers': {'om-browser': ('full', None)}, 'claude_fences': ()},
}


def browser_server_env(seat: str, server: str) -> dict[str, str]:
    scope, _ = ROLE_BROWSER_POLICY[seat]['servers'].get(server, ('none', ()))
    return {'OM_BROWSER_SCOPE': scope}


FOOTER_ROW = re.compile(
    r'^(?P<model>[A-Za-z0-9._-]+)\s+(?P<effort>low|medium|high|xhigh|max)\s+\u00b7\s+'
    r'(?P<session>[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})(?:\s+\u00b7\s+.*)?\Z',
    re.I,
)
FOOTER_DISPLAY_ROW = re.compile(
    r'^(?P<model>[A-Za-z0-9._-]+)\s+(?P<effort>low|medium|high|xhigh|max)(?:\s+\u00b7\s+.*)?\Z',
    re.I,
)


class RecordError(ValueError):
    """Invalid role identity, argument, or on-disk record."""

    def __init__(self, message='', *, reason=None):
        super().__init__(message)
        self.reason = reason


STANDING_CENSUS_DETAIL = re.compile(
    r'pid=(?:[1-9][0-9]{0,9}|unknown) '
    r'(?:comm=[A-Za-z0-9._-]{1,15} unit=[A-Za-z0-9._-]{1,20} )?'
    r'field=(?:stat|threads|cwd|exe|argv|fd|environ|inventory) '
    r'cause=(?:permission_denied|unreadable|malformed|identity_changed|live_threads|timeout|unverified)',
    re.ASCII,
)
STANDING_CENSUS_TIMEOUT = 'pid=unknown field=inventory cause=timeout'


class RoleProblem(Exception):
    """Typed refusal or lifecycle failure with outcome/code/message."""

    def __init__(self, outcome: str, code: str, message: str, *, detail: str | None = None,
                 conflict: str | None = None, record: dict | None = None, refused: bool = False):
        super().__init__(message)
        self.outcome = outcome
        self.code = code
        self.message = message
        self.detail = detail
        self.conflict = conflict
        self.record = record
        self.refused = refused


# ---------- Role placement, identity & bindings ----------

REPO_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,99}\Z')


def identity(role: str, project: str | None = None) -> tuple[str, str]:
    if role not in ROLES:
        raise RecordError('Unknown role: ' + str(role))
    if role == 'director':
        if project not in (None, 'os'):
            raise RecordError('The Director role belongs to os.')
        return 'director', 'os'
    if not isinstance(project, str) or not REPO_NAME.fullmatch(project) or '..' in project:
        raise RecordError('Lead role requires a valid registered repository name.')
    return 'lead', project


def placement(role: str, project: str | None = None) -> dict:
    role, project = identity(role, project)
    if role == 'director':
        return {
            'role': 'director',
            'project': 'os',
            'worktree': str(c.HOME / 'worktrees/os/director'),
            'branch': DIRECTOR_BRANCH,
            'title': 'Director',
            'parent': None,
        }
    info = resolve_lead_parent(project)
    return {
        'role': 'lead',
        'project': project,
        'worktree': str(c.HOME / 'worktrees' / project / 'lead'),
        'branch': 'os/lead' if project == 'os' else f'os/{project}-lead',
        'title': 'Lead',
        'parent': ('path:' + info['path']) if info['path'] else None,
    }


def _role_folder_exists(place) -> bool:
    return os.path.isdir(place['worktree'])


def _director_branch_problem(role: str, place: dict, existing=None) -> tuple[str, str] | None:
    """Hold Director launches and recovery when the saved record or local Git worktree is not on `place['branch']`."""
    if role != 'director':
        return None
    if existing is not None and existing.get('branch') != place['branch']:
        return ('role_binding_unverified',
                f"The saved director record is on branch {existing.get('branch')!r}, expected "
                f"{place['branch']!r}. Old saved Director records are not converted; nothing was started.")
    wt = pathlib.Path(place['worktree'])
    if not os.path.isdir(wt):
        return None
    try:
        os.lstat(wt / '.git')
    except FileNotFoundError:
        return None
    except OSError:
        return ('worktree_unverified',
                f"The folder {place['worktree']} has an unreadable .git entry; expected branch {place['branch']}.")
    from om_coordinator_launch import _git_current_branch
    actual = _git_current_branch(wt)
    if actual != place['branch']:
        found = actual or 'detached HEAD or unreadable branch'
        return ('worktree_unverified',
                f"The folder {place['worktree']} is on {found}, expected {place['branch']}. Nothing was started.")
    return None


def resolve_lead_parent(project: str | None = None, *, home=None, trees=None, repos=None) -> dict:
    """Single decision for a lead's Orca parent: the project's own protected director worktree, else ★ Director."""
    from om_coordinator_launch import RESERVED_ROLE_BRANCHES, _git_current_branch
    root = (pathlib.Path(home) if home is not None else c.HOME) / 'worktrees'
    global_director = str(root / 'os/director')
    if not project or project == 'os':
        return {'path': global_director, 'scope': 'global', 'problem': None}
    candidate = root / project / 'director'
    cand_str = str(candidate)
    try:
        cand_stat = os.lstat(candidate)
        on_disk = True
    except FileNotFoundError:
        cand_stat, on_disk = None, False
    except OSError:
        return {'path': None, 'scope': 'project', 'problem': f'{project} Director path is unreadable.'}
    orca_rows = None
    if trees is not None:
        orca_rows = [
            row for row in trees
            if isinstance(row, dict)
            and row.get('path') == cand_str
            and (row.get('hostId') == 'local' or row.get('host_id') == 'local')
            and row.get('isArchived') is not True and row.get('is_archived') is not True
        ]
    if not on_disk and not orca_rows:
        return {'path': global_director, 'scope': 'global', 'problem': None}
    known_repos = repos if repos is not None else c.config()['repos']
    if project not in known_repos:
        return {'path': None, 'scope': 'project', 'problem': f'{project} is not a registered project.'}
    if not on_disk or stat.S_ISLNK(cand_stat.st_mode) or not stat.S_ISDIR(cand_stat.st_mode):
        return {'path': None, 'scope': 'project', 'problem': f'{project} Director worktree is missing or not a plain directory.'}
    try:
        git_stat = os.lstat(candidate / '.git')
    except OSError:
        git_stat = None
    if git_stat is None or stat.S_ISLNK(git_stat.st_mode) or not stat.S_ISREG(git_stat.st_mode):
        return {'path': None, 'scope': 'project', 'problem': f'{project} Director is not a linked Git worktree.'}
    try:
        raw_gitdir = (candidate / '.git').read_text(encoding='utf-8', errors='replace').strip()
        if not raw_gitdir.startswith('gitdir:'):
            raise ValueError
        raw_target = raw_gitdir[len('gitdir:'):].strip()
        git_dir = pathlib.Path(raw_target)
        if not git_dir.is_absolute():
            git_dir = candidate / git_dir
        git_dir_real = git_dir.resolve(strict=True)
        expected_parent = ((pathlib.Path(home) if home is not None else c.HOME) / 'dev' / project / '.git' / 'worktrees').resolve(strict=True)
        raw_back = (git_dir_real / 'gitdir').read_text(encoding='utf-8', errors='replace').strip()
        back_path = pathlib.Path(raw_back)
        if not back_path.is_absolute():
            back_path = git_dir_real / back_path
        back_ref = back_path.resolve(strict=True)
        if git_dir_real.parent != expected_parent or back_ref != (candidate / '.git').resolve(strict=True):
            raise ValueError
    except (OSError, ValueError):
        return {'path': None, 'scope': 'project', 'problem': f'{project} Director does not belong to {project}.'}
    if _git_current_branch(candidate) not in (RESERVED_ROLE_BRANCHES - {'orca/ce-lead'}):
        return {'path': None, 'scope': 'project', 'problem': f'{project} Director is not on a reserved Director branch.'}
    if orca_rows is not None:
        valid = [row for row in orca_rows if row.get('isMainWorktree') is False or row.get('is_main') is False]
        if len(orca_rows) != 1 or len(valid) != 1:
            return {'path': None, 'scope': 'project', 'problem': f'{project} Director is missing or ambiguous in Orca.'}
    return {'path': cand_str, 'scope': 'project', 'problem': None}


def _is_selector_not_found(reply) -> bool:
    if not isinstance(reply, dict) or reply.get('ok') is not False:
        return False
    err = reply.get('error')
    code = err.get('code') if isinstance(err, dict) else reply.get('code')
    return code == 'selector_not_found'


def _complete_local_worktree_for_path(wt, expected_path: str) -> bool:
    """Return True only when an Orca `worktree show` row is a complete local record for `expected_path`."""
    return (isinstance(wt, dict)
            and wt.get('path') == expected_path
            and wt.get('hostId') == 'local'
            and isinstance(wt.get('id'), str) and bool(wt['id'])
            and isinstance(wt.get('instanceId'), str) and bool(wt['instanceId'])
            and isinstance(wt.get('isMainWorktree'), bool)
            and (wt.get('isArchived') is None or isinstance(wt.get('isArchived'), bool)))


def lead_parent(project: str | None = None, *, home=None, trees=None, repos=None) -> str:
    info = resolve_lead_parent(project, home=home, trees=trees, repos=repos)
    if info['problem']:
        raise ValueError(info['problem'])
    return 'path:' + info['path']


def session_pattern(agent: str | None):
    if agent == 'hermes':
        return HERMES_SESSION
    if agent == 'antigravity':
        return HERMES_SESSION
    return UUID_RE


def runtime_binding(row: dict | None) -> dict:
    if not isinstance(row, dict):
        return {}
    return {
        'role': row.get('role'),
        'project': row.get('project'),
        'worktree': row.get('worktree'),
        'branch': row.get('branch'),
        'terminal': row.get('terminal'),
        'run': row.get('run'),
        'incarnation': row.get('incarnation'),
        'host': row.get('host'),
        'boot_id': row.get('boot_id'),
        'orca_runtime': row.get('orca_runtime'),
        'provider_session': row.get('provider_session'),
        'provider_process': row.get('provider_process'),
    }


def proof_binding(row: dict | None) -> dict:
    if not isinstance(row, dict):
        return {}
    return {**runtime_binding(row), 'worktree_identity': row.get('worktree_identity')}


def slot_exited(record: dict | None, handle: str | None, incarnation: str | None) -> bool:
    if not isinstance(record, dict) or not handle or not incarnation:
        return False
    for entry in record.get('runtime_history') or ():
        if not isinstance(entry, dict):
            continue
        prior = entry.get('prior') if isinstance(entry.get('prior'), dict) else entry
        if prior.get('terminal') == handle and prior.get('incarnation') == incarnation:
            return True
    return False


def run_terminal_exited(record: dict | None, run: str | None, handle: str | None) -> bool:
    if not isinstance(record, dict) or not run:
        return False
    for entry in record.get('runtime_history') or ():
        if not isinstance(entry, dict):
            continue
        prior = entry.get('prior') if isinstance(entry.get('prior'), dict) else entry
        if prior.get('run') == run and (handle is None or prior.get('terminal') == handle):
            return True
    return False


def admitted_route(row: dict | None, store=None) -> dict:
    if isinstance(row, dict):
        for key in ('requested_route', 'effective_route'):
            route = _route(row.get(key))
            if route is not None:
                return route
        role = row.get('role')
        if role in ROUTES:
            return default_route(role, row.get('project'))
    return dict(ROUTES['director'])


# ---------- Persistence (`RoleRecords`) ----------

class RoleRecords:
    """Atomic JSON persistence for standing role seats under `<store>/roles/`."""

    def __init__(self, store=None):
        self.store = store or st.Store()
        self.root = self.store.root / 'roles'

    def _path(self, role: str, project: str | None = None) -> pathlib.Path:
        role, project = identity(role, project)
        name = 'director' if role == 'director' else f'lead-{project}'
        return self.root / (name + '.json')

    def _read_path(self, path: pathlib.Path) -> dict | None:
        try:
            data = st.read_json(path)
        except (FileNotFoundError, OSError, ValueError, st.StoreError):
            return None
        return data if isinstance(data, dict) else None

    def _read_path_strict(self, path: pathlib.Path, role: str, project: str) -> dict | None:
        try:
            data = st.read_json(path)
        except FileNotFoundError:
            return None
        if not isinstance(data, dict):
            raise RecordError(f'Role record for {role}/{project} must be a JSON object.')
        if data.get('role') != role:
            raise RecordError(f'Role record for {role}/{project} has mismatched role.')
        if role == 'lead' and data.get('project') != project:
            raise RecordError(f'Role record for {role}/{project} has mismatched project.')
        if role == 'director' and data.get('project') not in (None, 'os'):
            raise RecordError('Director role record has mismatched project.')
        state = data.get('state')
        if state not in STATES:
            raise RecordError(f'Role record for {role}/{project} has invalid state.')
        if state == 'running':
            run_id = data.get('run')
            if not isinstance(run_id, str) or not run_id.strip():
                raise RecordError(f'Running role record for {role}/{project} is missing a valid Run ID.')
        return data

    def get_locked(self, role: str, project: str | None = None, *, include_unstarted: bool = False,
                   strict: bool = False) -> dict | None:
        if strict:
            role, project = identity(role, project)
            row = self._read_path_strict(self._path(role, project), role, project)
        else:
            row = self._read_path(self._path(role, project))
        if not row:
            return None
        if not include_unstarted and row.get('state') == 'unstarted':
            return None
        return row

    def get(self, role: str, project: str | None = None, *, include_unstarted: bool = False,
            strict: bool = False) -> dict | None:
        with st.admission_lock(self.store):
            return self.get_locked(role, project, include_unstarted=include_unstarted, strict=strict)

    def rows(self, *, include_unstarted: bool = False) -> list[dict]:
        if not self.root.is_dir():
            return []
        found = []
        for path in sorted(self.root.glob('*.json')):
            row = self._read_path(path)
            if row and (include_unstarted or row.get('state') != 'unstarted'):
                found.append(row)
        return found

    def inspect_rows(self, *, include_unstarted: bool = False) -> dict:
        """Strictly read-only role inventory distinguishing inaccessible or corrupt records from empty."""
        try:
            names = sorted(name for name in os.listdir(self.root) if name.endswith('.json'))
        except FileNotFoundError:
            return {'ok': True, 'code': None, 'detail': None, 'rows': [], 'errors': []}
        except PermissionError:
            msg = 'Role records directory is not readable (run with sudo).'
            return {'ok': False, 'code': 'roles_unreadable', 'detail': msg, 'rows': [],
                    'errors': [{'file': str(self.root), 'code': 'roles_unreadable', 'detail': msg}]}
        except OSError as exc:
            msg = f'Role records directory could not be read ({exc.strerror or type(exc).__name__}).'
            return {'ok': False, 'code': 'roles_unreadable', 'detail': msg, 'rows': [],
                    'errors': [{'file': str(self.root), 'code': 'roles_unreadable', 'detail': msg}]}

        found, errors = [], []
        for name in names:
            path = self.root / name
            if name == 'director.json':
                exp_role, exp_project = 'director', 'os'
            elif name.startswith('lead-') and len(name) > len('lead-.json'):
                exp_role, exp_project = 'lead', name[len('lead-'):-len('.json')]
            else:
                errors.append({'file': name, 'role': None, 'project': None,
                               'code': 'role_record_unreadable',
                               'detail': f'Unexpected role record filename: {name}'})
                continue
            try:
                data = st.read_json(path, strict=True)
            except PermissionError:
                errors.append({'file': name, 'role': exp_role, 'project': exp_project,
                               'code': 'role_record_unreadable',
                               'detail': f'Role record {name} is not readable (run with sudo).'})
                continue
            except (OSError, ValueError, st.StoreError) as exc:
                errors.append({'file': name, 'role': exp_role, 'project': exp_project,
                               'code': 'role_record_unreadable',
                               'detail': f'Role record {name} is unreadable or invalid: {exc}'})
                continue
            if (not isinstance(data, dict) or data.get('role') != exp_role
                    or (exp_role == 'lead' and data.get('project') != exp_project)
                    or (exp_role == 'director' and data.get('project') not in (None, 'os'))
                    or data.get('state') not in STATES
                    or not isinstance(data.get('worktree'), str) or not data['worktree']):
                errors.append({'file': name, 'role': exp_role, 'project': exp_project,
                               'code': 'role_record_invalid',
                               'detail': f'Role record {name} failed schema validation.'})
                continue
            if include_unstarted or data.get('state') != 'unstarted':
                found.append(data)
        ok = not errors
        return {'ok': ok, 'code': None if ok else 'role_record_unreadable',
                'detail': None if ok else errors[0]['detail'], 'rows': found, 'errors': errors}

    def change(self, role: str, project: str | None, mutate, *, create: dict | None = None) -> dict:
        with st.admission_lock(self.store):
            return self.change_locked(role, project, mutate, create=create)

    def change_locked(self, role, project, mutate, *, create=None):
        role, project = identity(role, project)
        path = self._path(role, project)
        self.root.mkdir(mode=0o750, parents=True, exist_ok=True)
        row = self._read_path(path)
        if row is None:
            if create is None:
                raise RecordError(f'No role record for {role}/{project}.')
            row = copy.deepcopy(create)
        else:
            row = copy.deepcopy(row)
        before = st.canonical(row) if path.exists() else None
        prev_session = row.get('provider_session')
        mutate(row)
        if row.get('provider_session') != prev_session:
            obs = row.get('session_observation')
            if isinstance(obs, dict) and obs.get('id') != row.get('provider_session'):
                row.pop('session_observation', None)
        if not path.exists() or st.canonical(row) != before:
            row['updated_at'] = time.time()
            st.write_atomic(path, st.canonical(row))
        return row

    def reserved(self) -> list[dict]:
        return [row for row in self.rows() if row.get('state') != 'retired']

    def operation_references_locked(self) -> set[str]:
        refs = set()
        if not self.root.is_dir():
            return refs
        for path in sorted(self.root.glob('*.json')):
            row = self._read_path(path)
            if not row:
                continue
            for key in ('operation', 'last_operation'):
                val = row.get(key)
                if isinstance(val, str) and st.OP_ID.fullmatch(val):
                    refs.add(val)
            pending = row.get('pending')
            if isinstance(pending, dict) and isinstance(pending.get('operation'), str):
                refs.add(pending['operation'])
        return refs


def read_role(store, role: str, project: str | None = None, *, strict: bool = False) -> dict | None:
    return RoleRecords(store).get(role, project, strict=strict)


def role_reservations(store=None) -> list[dict]:
    return RoleRecords(store).reserved()


# ---------- FB-9: HQ-2 MCP/deny flags & FF-2 Director state card hooks ----------

def _accepted_role_mcp_flags(role: str | None, agent: str) -> list[list[str]]:
    return [role_mcp_flags(role, agent)]


def role_mcp_flags(role: str | None, agent: str, *, mcp=None) -> list[str]:
    """Block browser tools at launch for standing seats without browser access."""
    seat = ROLE_BROWSER_POLICY.get(role)
    if agent == 'claude' and seat is not None and '--strict-mcp-config' not in seat['claude_fences']:
        return []
    if mcp is False or (seat is not None and not seat['servers']):
        if agent == 'claude':
            return ['--strict-mcp-config', '--mcp-config', EMPTY_CLAUDE_MCP_CONFIG,
                    '--disallowed-tools', ','.join('mcp__' + name for name in ROLE_DENIED_MCP_SERVERS)]
        if agent == 'codex':
            flags = []
            for name in ROLE_DENIED_MCP_SERVERS:
                flags += ['--config', f'mcp_servers.{name}.enabled=false']
            return flags
        return []
    return []


def role_browser_env(role: str) -> dict[str, str]:
    """Declare the base adapter scope. Per-server configured declarations handle scoped exceptions."""
    return {**browser_server_env(role, 'om-browser'), 'OM_BROWSER_ROLE': role.capitalize()}


def agent_executable(agent: str) -> str:
    from om_toolchain import LAUNCHERS
    if agent in ('antigravity', 'agy'):
        return str(LAUNCHERS.get('antigravity') or LAUNCHERS.get('agy') or '/usr/bin/agy')
    return str(LAUNCHERS[agent])


def provider_executable(role: str) -> str:
    return agent_executable(ROUTES[role]['agent'])


def writes_checked(adapter, effect_check):
    """The same Orca adapter, asking `effect_check` again before each of its writes."""
    if effect_check is None:
        return adapter
    checked, orca = copy.copy(adapter), adapter.orca

    def call(*words, write=False, launch=None, **options):
        if write:
            effect_check()
        return _role_dispatch(orca, words, launch, write=write, **options)

    call.checks_writes = True
    checked.orca = call
    return checked


def answers_noted(adapter):
    """The same Orca and Pod adapter, which lists in `unanswered` each read that got no answer: its own, and in this
    thread every process scan or command that ran out of time (`om_core.note_unanswered`).

    The one rule for a seat that comes back after an Orca start (#1304): when a read stayed unanswered and the seat is
    not back, it waits and the sweep asks again, whatever its hold is called. A refusal is an answer, so it is no entry."""
    noted, silent = copy.copy(adapter), {
        'orca': lambda reply: not isinstance(reply, dict) or reply.get('ok') is not True and reply.get('outage') is not False,
        'call': lambda reply: reply[0] is None, 'pod_objectives': lambda _rows: False}
    noted.unanswered = []
    c.UNANSWERED.set(noted.unanswered)

    def watch(name, real):
        def read(*words, **options):
            missed = f"{name} {' '.join(map(str, words[:2]))}".strip()
            try:
                reply = real(*words, **options)
            except Exception as error:
                if not options.get('write') and (isinstance(error, (OSError, subprocess.SubprocessError)) or getattr(
                        error, 'code', None) in ('pod_unavailable', 'read_cleanup_unknown')):
                    noted.unanswered.append(missed)
                raise
            if not options.get('write') and silent[name](reply):
                noted.unanswered.append(missed)
            return reply
        return read

    for name in silent:
        if callable(getattr(adapter, name, None)):
            setattr(noted, name, watch(name, getattr(adapter, name)))
    return noted


def _sidebar_best_effort(adapter, row: dict, **names) -> None:
    """Name the role's Orca worktree and tab. Best effort: the lifecycle change already happened, so a naming
    failure never undoes it; it is reported on stderr (the unit's journal) instead of being dropped."""
    try:
        adapter.apply_sidebar_name(row, **names)
    except Exception as e:
        from om_redact import sanitize
        print('warning: the Orca name of ' + str(row.get('role')) + ' ' + str(row.get('project')) + ' was not applied: '
              + type(e).__name__ + ': '
              + sanitize(str(e))[0][:200], file=sys.stderr)


def _lead_parent_best_effort(adapter, row: dict, *, allow_director_move: bool = False, trees=None,
                             warnings: list | None = None) -> str | None:
    """Parent a running lead under its Director in Orca. Best effort like the name: a failure is reported, never undone."""
    if row.get('role') != 'lead':
        return
    try:
        return adapter.apply_lead_parent(row, allow_director_move=allow_director_move, trees=trees)
    except Exception as e:
        from om_redact import sanitize
        warning = ('the Orca parent of lead ' + str(row.get('project')) + ' was not applied: '
                   + type(e).__name__ + ': ' + sanitize(str(e))[0][:200])
        print('warning: ' + warning, file=sys.stderr)
        if warnings is not None:
            warnings.append(warning)
    return None


def launch_title(row: dict) -> str:
    role = row.get('role')
    if role in ('director', 'lead'):
        from om_orca_names import tab_title
        route = admitted_route(row)
        return tab_title(role, model=route['model'], effort=route['effort'], repo=row.get('project'))
    return row.get('title') or 'Lead'


def _is_legacy_role_title(role: str, title: str, route: dict, *, project=None) -> bool:
    """Return True only for exact old/default role titles safe to normalize on already-running seats."""
    from om_orca_names import DEFAULT_ROUTES, LEAD_NAME, LEAD_REPO_LIMIT, format_comment, route_label
    prefix = 'Director' if role == 'director' else 'Lead'
    label = route_label(route['model'], route['effort'])
    known = {prefix, f'{prefix} · {label}'}
    if role == 'lead' and project:
        known.add(LEAD_NAME)
        known.add(f'{prefix} │ {label}')
        known.update(f'{prefix} │ {route_label(*default)}' for default in
                     (DEFAULT_ROUTES['lead'], ('opus', 'med')))
        known.add(f'{prefix} │ {label} │ {format_comment(project, limit=LEAD_REPO_LIMIT)}')
    if role in DEFAULT_ROUTES:
        known.add(f'{prefix} · {route_label(*DEFAULT_ROUTES[role])}')
    return title in known


def status_task(row: dict) -> str:
    return row.get('status_task') or ('director' if row.get('role') == 'director' else 'lead')


def _give_to_owner(fd: int) -> None:
    """A root writer leaves the status folders and files it creates with their owner."""
    if os.geteuid() == 0:
        os.fchown(fd, *c.uidgid())


def status_directory(path: pathlib.Path, *, create: bool = False, private: bool = True):
    """No-follow descriptor walk; only fixed CE scratch components are created."""
    path = pathlib.Path(path)
    owner = c.uidgid()[0]
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in path.parts[1:]:
            created = False
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                    created = True
                except FileExistsError:
                    pass
            next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            os.close(fd)
            fd = next_fd
            if created:
                _give_to_owner(fd)
            info = os.fstat(fd)
            sticky_root = info.st_uid == 0 and info.st_mode & stat.S_ISVTX
            if info.st_uid not in (0, owner) or info.st_mode & 0o022 and not sticky_root:
                raise RecordError('Unsafe native status directory.')
        if os.fstat(fd).st_uid != owner or private and os.fstat(fd).st_mode & 0o077:
            raise RecordError('Unsafe native status leaf directory.')
        return fd
    except BaseException:
        os.close(fd)
        raise


def write_status_file(path: pathlib.Path, raw: bytes, *, publish=None, rollback=None,
                      keep_staging_until_synced: bool = False) -> None:
    """Stage a native status file atomically under a directory lock."""
    path = pathlib.Path(path)
    directory = status_directory(path.parent, create=True)
    temp = '.' + path.stem + '.' + secrets.token_hex(8)
    staged_id = None
    locked = False
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=directory)
        with os.fdopen(fd, 'wb') as output:
            if keep_staging_until_synced:
                info = os.fstat(output.fileno())
                staged_id = (info.st_dev, info.st_ino)
            _give_to_owner(output.fileno())
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())
        if publish is None:
            os.replace(temp, path.name, src_dir_fd=directory, dst_dir_fd=directory)
            temp = None
            os.fsync(directory)
        else:
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
            publish(directory, temp)
            if keep_staging_until_synced:
                os.fsync(directory)
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(temp, dir_fd=directory)
                temp = None
                with contextlib.suppress(OSError):
                    os.fsync(directory)
            else:
                temp = None
                os.fsync(directory)
    except BaseException:
        if locked and rollback is not None:
            with contextlib.suppress(Exception):
                rollback(directory)
        raise
    finally:
        try:
            if temp is not None:
                if keep_staging_until_synced:
                    if staged_id is not None:
                        with contextlib.suppress(FileNotFoundError, OSError):
                            tinfo = os.stat(temp, dir_fd=directory, follow_symlinks=False)
                            if (tinfo.st_dev, tinfo.st_ino) == staged_id and tinfo.st_nlink == 1:
                                try:
                                    dinfo = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
                                    same_dest = (dinfo.st_dev, dinfo.st_ino) == staged_id
                                except FileNotFoundError:
                                    same_dest = False
                                if not same_dest:
                                    os.unlink(temp, dir_fd=directory)
                else:
                    with contextlib.suppress(FileNotFoundError, OSError):
                        os.unlink(temp, dir_fd=directory)
        finally:
            os.close(directory)


STATUS_FILE_MAX_BYTES = 2048


def read_status_entry(directory: int, name: str):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != c.uidgid()[0] or info.st_mode & 0o077
                or info.st_nlink != 1 or info.st_size > STATUS_FILE_MAX_BYTES):
            raise RecordError('Unsafe native status projection.')
        return json.loads(stream.read(STATUS_FILE_MAX_BYTES + 1))


def read_status_file(path: pathlib.Path):
    path = pathlib.Path(path)
    directory = status_directory(path.parent)
    try:
        return read_status_entry(directory, path.name)
    finally:
        os.close(directory)


def status_path(project: str, nonce: str, task: str = 'lead') -> pathlib.Path:
    if not isinstance(project, str) or not REPO_NAME.fullmatch(project) or '..' in project:
        raise RecordError('Invalid status project.')
    if not isinstance(nonce, str) or not NONCE_RE.fullmatch(nonce):
        raise RecordError('Invalid status nonce.')
    if not isinstance(task, str) or not c.SLUG.fullmatch(task):
        raise RecordError('Invalid status task.')
    return CLAUDE_STATUS_DIR / project / task / (nonce + '.json')


def statusline_settings(row: dict, *, topic: str | None = None) -> dict:
    task = status_task(row)
    nonce = row.get('status_nonce') or uuid.uuid4().hex
    status_path(row['project'], nonce, task)
    bootstrap = ("import sys; sys.path.insert(0, '/usr/local/lib/om/lib'); "
                 "import om_roles_thin; raise SystemExit(om_roles_thin.statusline_main(sys.argv[1:]))")
    args = [task] if task != 'lead' or topic is not None else []
    if topic is not None:
        args.extend(['analyst', topic])
    command = shlex.join(['/usr/bin/python3', '-I', '-c', bootstrap, row['project'], nonce, *args])
    return {'promptSuggestionEnabled': False,
            'statusLine': {'type': 'command', 'command': command, 'refreshInterval': STATUSLINE_REFRESH_SECONDS}}


def statusline_matches(line, expected):
    """Check the exact launcher callback, including those already running at the old cadence."""
    return any(line == dict(expected, refreshInterval=seconds) for seconds in STATUSLINE_INTERVALS)


def footer_config_args(*, include_usage: bool = False) -> list[str]:
    return ['--config', 'tui.status_line=' + json.dumps(list(FOOTER_ITEMS if include_usage else FOOTER_ITEMS[:2]))]


def provider_launch_projection(row: dict) -> dict:
    """Launch parameters shared by command builders, including FF-2 Director state-card hooks."""
    from om_coordinator_launch import CLAUDE_REMOVE_ENV
    route = dict(row['requested_route'])
    reuse = row.get('session_reuse') or {}
    agent = route.get('agent')
    settings = {}
    if agent == 'claude':
        settings = (statusline_settings(row) if row.get('status_nonce') or row.get('role') in ROUTES
                    else {'promptSuggestionEnabled': False})
        if row.get('role') == 'director':
            import om_director_card
            settings.setdefault('hooks', {}).update(om_director_card.hook_settings())
        elif row.get('role') == 'lead' and row.get('project') == 'os':
            import om_lead_mail
            settings.setdefault('hooks', {}).update(om_lead_mail.hook_settings())
    return {
        'route': route,
        'session': (reuse.get('session') if reuse.get('mode') == 'resumed' else None)
                   or row.get('requested_provider_session') or row.get('provider_session'),
        'session_mode': 'resumed' if reuse.get('mode') == 'resumed' else 'started',
        'project': row.get('project'),
        'worktree': row.get('worktree'),
        'title': launch_title(row),
        'branch': row.get('branch'),
        'run': row.get('run'),
        'boot_id': row.get('boot_id'),
        'host': 'local',
        'connected': True,
        'status_task': status_task(row) if agent == 'claude' else None,
        'status_nonce': row.get('status_nonce') if agent == 'claude' else None,
        'settings': settings,
        'remove_env': list(CLAUDE_REMOVE_ENV) if agent == 'claude' else [],
        'hermes_release': None,
    }


def claude_autocompact_window(role: str | None, project: str | None, route: dict | None) -> str | None:
    """Return the Claude Code `--autocompact` window for Director, os lead, and pod lead."""
    if not isinstance(route, dict) or route.get('agent') != 'claude':
        return None
    if role == 'director' or (role == 'lead' and project in CLAUDE_AUTOCOMPACT_LEAD_REPOS):
        return CLAUDE_AUTOCOMPACT_WINDOW
    return None


def _claude_provider_args(row: dict, projection: dict, *, include_autocompact: bool = True,
                          mcp_flags: list[str] | None = None, body: str = '',
                          status_interval: int = STATUSLINE_REFRESH_SECONDS) -> list[str]:
    route = projection['route']
    session_flag = '--resume' if projection['session_mode'] == 'resumed' else '--session-id'
    session_args = [session_flag, projection['session']] if projection['session'] else []
    autocompact = (claude_autocompact_window(row.get('role'), projection.get('project'), route)
                   if include_autocompact else None)
    autocompact_args = ['--autocompact', autocompact] if autocompact else []
    flags = role_mcp_flags(row['role'], 'claude') if mcp_flags is None else mcp_flags
    settings = projection['settings']
    if status_interval != STATUSLINE_REFRESH_SECONDS:
        settings = dict(settings, statusLine=dict(settings['statusLine'], refreshInterval=status_interval))
    return ['--model', route['model'], '--effort', route['effort'],
            '--name', projection['title'], *session_args, *autocompact_args,
            '--settings', json.dumps(settings, sort_keys=True),
            *flags, *([body] if body else [])]


def _accepted_pending_director_argvs(draft: dict) -> list[list[str]]:
    """Exact accepted Claude argvs (without argv[0]) for pending fresh Director reestablish recovery.

    Accepts the restricted Director launch forms, including pending launches
    created before the autocompact and status-line updates.
    """
    projection = provider_launch_projection(draft)
    mcp_flags = role_mcp_flags('director', 'claude')
    return [_claude_provider_args(draft, projection, include_autocompact=autocompact, mcp_flags=mcp_flags,
                                  status_interval=seconds)
            for seconds in STATUSLINE_INTERVALS for autocompact in (True, False)]


def _codex_folder_args(folder):
    # CLI dotted keys split on every dot. Keep the entire path in a TOML string value's table.
    key = json.dumps(str(folder), ensure_ascii=False)
    return ['--config', 'projects={' + key + '={trust_level="trusted"}}']


def codex_folder_trust(project, worktree):
    """Grant only this launch, after verifying provenance and both Codex homes."""
    import tomllib
    from om_manage import read_regular_stable
    from om_project_create import owned_project_folder, root_of

    if not owned_project_folder(project, worktree):
        return []
    folder = pathlib.Path(worktree)
    homes = {c.HOME/'.local/state/codex', c.HOME/'.config/orca/codex-runtime-home/home'}
    if active := os.environ.get('CODEX_HOME'):
        homes.add(pathlib.Path(active))
    try:
        for home in homes:
            _, raw = read_regular_stable(home/'config.toml', require_single_link=True)
            if raw is None:
                continue
            projects = tomllib.loads(raw.decode()).get('projects', {})
            if not isinstance(projects, dict):
                return []
            for key in (str(folder), str(root_of(project))):
                entry = projects.get(key, {})
                if not isinstance(entry, dict) or entry.get('trust_level', 'trusted') != 'trusted':
                    return []
    except (OSError, ValueError, RecursionError):
        return []
    return _codex_folder_args(folder)


def _lead_trust_args(row):
    if row['role'] == 'lead' and row['requested_route']['agent'] == 'codex':
        return codex_folder_trust(row['project'], row['worktree'])
    return []


def without_codex_folder_args(argv, worktree):
    """Match the optional suffix against the observed cwd, without redoing a network lookup."""
    if worktree and argv[-2:] == _codex_folder_args(worktree):
        return argv[:-2]
    return argv


def provider_argv(row: dict, body: str = '') -> list[str]:
    """Build exact provider CLI argv with HQ-2 MCP/deny flags & FF-2 Director card hooks."""
    projection = provider_launch_projection(row)
    route = projection['route']
    if route.get('agent') not in ('claude', 'codex', 'antigravity') or row.get('role') not in ROUTES:
        raise RoleProblem('failed', 'unsupported_route', 'Standing roles run on Claude or Codex only.')
    if route.get('agent') == 'antigravity' and row.get('role') in ACTIVE_ROLES:
        raise RoleProblem(
            'failed', 'mcp_scope_unenforceable',
            'Antigravity standing roles cannot enforce HQ-2 MCP scoping flags yet; use Claude or Codex.',
        )
    executable = agent_executable(route['agent'])
    mcp_flags = role_mcp_flags(row['role'], route['agent'])
    if route['agent'] == 'codex':
        return [executable,
                *(['resume', projection['session']] if projection['session_mode'] == 'resumed' and projection['session'] else []),
                '--model', route['model'], '--config', 'model_reasoning_effort="' + route['effort'] + '"',
                *footer_config_args(include_usage=True), *mcp_flags, *([body] if body else [])]
    if route['agent'] == 'antigravity':
        model = route['model']
        eff = route.get('effort') or ''
        wire_model = model if (not eff or model.lower().endswith('-' + eff.lower())) else f'{model}-{eff}'
        return [executable, 'chat', '--model', wire_model, *([body] if body else [])]
    return [executable, *_claude_provider_args(row, projection, mcp_flags=mcp_flags, body=body)]


# ---------- Usage, statusline & passive display readers (Claude / Codex / AGY) ----------

def status_rate_limits(value) -> dict:
    """Validate active Claude statusLine subscription windows (shared with om_claude_usage)."""
    result = {}
    if isinstance(value, dict):
        for name in ('five_hour', 'seven_day'):
            window = value.get(name)
            if not isinstance(window, dict):
                continue
            percent, reset = window.get('used_percentage'), window.get('resets_at')
            if (type(percent) in (float, int) and math.isfinite(percent) and 0 <= percent <= 100
                    and type(reset) in (float, int) and math.isfinite(reset) and time.time() < reset <= 2**53):
                result[name] = {'used_percentage': percent, 'resets_at': reset}
    return result


def usage_observation(value, observed_at) -> dict:
    windows = status_rate_limits(value)
    return {
        'state': ('window_exhausted' if any(v['used_percentage'] >= 100 for v in windows.values())
                  else 'observed') if windows else 'unknown',
        'source': 'claude-statusline' if windows else None,
        'windows': windows,
        'observed_at': observed_at if windows else None,
    }


def statusline_main(argv, *, stream=None) -> int:
    """Installed Claude statusLine callback writing strict nonsecret model/rate-limit JSON."""
    if len(argv) < 2:
        return 0
    project, nonce = argv[0], argv[1]
    task = argv[2] if len(argv) >= 3 else 'lead'
    topic = argv[4] if len(argv) >= 5 and argv[3] == 'analyst' else None
    try:
        target = status_path(project, nonce, task)
    except RecordError:
        return 0
    raw = (stream or sys.stdin).read(65536)
    try:
        payload = json.loads(raw) if raw else {}
    except ValueError:
        return 0
    if not isinstance(payload, dict):
        return 0
    model = payload.get('model') if isinstance(payload.get('model'), dict) else {}
    model_id = model.get('id') if isinstance(model.get('id'), str) else None
    effort = payload.get('reasoning_effort') or payload.get('effort')
    out = {
        'schema': 1,
        'observed_at': time.time(),
        'model': model_id,
        'effort': effort if isinstance(effort, str) else None,
        'session_id': payload.get('session_id') if isinstance(payload.get('session_id'), str) else None,
        'rate_limits': status_rate_limits(payload.get('rate_limits')),
    }
    try:
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        st.write_atomic(target, st.canonical(out), mode=0o600)
    except OSError:
        pass
    if topic:
        print(f'◆ Analyst · {topic}')
    elif model_id:
        print(f'{model_id}' + (f' · {effort}' if effort else ''))
    return 0


def complete_display_screen(frame: dict, handle: str, *, allow_draft: bool = False) -> bool:
    if not isinstance(frame, dict) or frame.get('handle') != handle:
        return False
    tail = frame.get('tail')
    if not isinstance(tail, list) or not tail or any(not isinstance(row, str) for row in tail):
        return False
    # Orca marks a long screen truncated when it cuts the oldest rows. The footer is the bottom row, so a truncated
    # screen still holds it while the read ends at the latest cursor; any other truncated read may miss it.
    if frame.get('truncated') is True and not (
            frame.get('source') == 'screen' and frame.get('limited') is False
            and isinstance(frame.get('latestCursor'), str) and frame['latestCursor']
            and frame.get('nextCursor') == frame['latestCursor']):
        return False
    return True


def _codex_footer_match(value, *, pattern=FOOTER_ROW):
    if not isinstance(value, list) or len(value) > 100 or any(not isinstance(line, str) for line in value):
        return None
    if sum(len(line) for line in value) > 16000 or any('\x1b' in line for line in value):
        return None
    rows = [line.strip() for line in value]
    filled = [index for index, line in enumerate(rows) if line]
    prompts = [index for index in filled if rows[index].startswith('\u203a')]
    hits = [index for index in filled[-3:] if prompts and index > prompts[-1] and pattern.fullmatch(rows[index])]
    if len(hits) != 1:
        return None
    above = [index for index in filled if index < hits[0]]
    if not above or not rows[above[-1]].startswith('\u203a'):
        return None
    return pattern.fullmatch(rows[hits[0]])


def codex_footer(value):
    found = _codex_footer_match(value)
    if found is None:
        return None, None
    return {'agent': 'codex', 'model': found['model'].lower(), 'effort': found['effort'].lower()}, found['session']


def codex_display(value):
    found = _codex_footer_match(value, pattern=FOOTER_DISPLAY_ROW)
    if found is None:
        return None, None
    strict = FOOTER_ROW.fullmatch(found.string)
    return {'agent': 'codex', 'model': found['model'].lower(), 'effort': found['effort'].lower()}, (
        strict['session'] if strict else None)


def claude_display(value):
    if (not isinstance(value, list) or len(value) > 100 or any(not isinstance(row, str) for row in value)
            or sum(len(row) for row in value) > 16000 or any('\x1b' in row for row in value)):
        return None, None
    rows = [row.strip() for row in value if row.strip()]
    rules = [index for index, row in enumerate(rows) if re.fullmatch(r'─{12,}', row)]
    if len(rules) < 2:
        return None, None
    before, after = rules[-2:]
    if not len(rows) - 4 <= after < len(rows) - 1 or not any(row.startswith('❯') for row in rows[before + 1:after]):
        return None, None
    if rows[after + 1].startswith('◆ Analyst · '):
        return None, None
    names = re.findall(r'(?<![\w-])(Opus|Sonnet|Haiku|Fable) +(\d{1,2}(?:\.\d{1,2}){1,2})'
                       r'\s*(?:·\s*)?(low|medium|high|xhigh|max)\b', rows[after + 1], re.I)
    if len(names) != 1:
        return None, None
    family, version, effort = names[0]
    return {'agent': 'claude', 'model': 'claude-' + family.lower() + '-' + version.replace('.', '-'),
            'effort': effort.lower()}, None


def codex_usage(value) -> dict:
    unknown = {'state': 'unknown', 'source': None}
    found = _codex_footer_match(value)
    if found is None:
        return unknown
    suffix = found.string[found.end('session'):]
    if not suffix.startswith(' \u00b7 '):
        return unknown
    windows = {}
    for part in suffix[3:].split(' \u00b7 '):
        metric = re.fullmatch(r'(5h|weekly) (100|[1-9]?[0-9])% left', part)
        if metric is None or metric[1] in windows:
            return unknown
        windows[metric[1]] = {'remaining_percent_rounded': int(metric[2]), 'resets_at': None}
    return {'state': 'unknown', 'source': 'codex-footer', 'windows': windows}


def _read_screen_display(orca, terminal, *, budget=10.0, parser=codex_display):
    if budget <= 0:
        return None, None
    panel = orca('terminal', 'read', '--terminal', terminal, '--screen', '--limit', '2000', timeout=min(5, budget))
    if not isinstance(panel, dict) or panel.get('ok') is not True:
        return None, None
    frame = (panel.get('result') or {}).get('terminal')
    if not complete_display_screen(frame, terminal, allow_draft=True):
        return None, None
    return parser(frame['tail'][-100:])


def read_codex_footer(orca, terminal, *, budget=10.0, with_usage=False):
    route, sess = _read_screen_display(orca, terminal, budget=budget, parser=codex_footer)
    if with_usage:
        return route, sess, {'state': 'unknown', 'source': None}
    return route, sess


def read_codex_display(orca, terminal, *, budget=10.0):
    return _read_screen_display(orca, terminal, budget=budget, parser=codex_display)


def read_antigravity_display(orca, terminal, *, budget=10.0):
    """Passive display reader for Antigravity (FB-9: never misroutes to Codex footer parsing)."""
    return None, None


# ---------- Kernel / proc helpers ----------

def process_stat(pid: int, *, proc=pathlib.Path('/proc'), include_session: bool = False) -> dict:
    path = pathlib.Path(proc) / str(pid)
    try:
        info = path.stat()
        raw = (path / 'stat').read_text()
    except (FileNotFoundError, ProcessLookupError):
        raise
    except OSError as error:
        raise RecordError(str(error)) from None
    fields = raw.rpartition(')')[2].split()
    if len(fields) < 20:
        raise RecordError('Malformed /proc stat')
    if fields[0] in ('Z', 'X', 'x'):
        raise RecordError('Process exited')
    row = {'pid': int(pid), 'uid': info.st_uid, 'parent': int(fields[1]), 'start_ticks': fields[19]}
    if include_session:
        row.update(group=int(fields[2]), session=int(fields[3]), tty=int(fields[4]), foreground=int(fields[5]))
    return row


def provider_process(pid: int, *, proc=pathlib.Path('/proc')) -> dict | None:
    if type(pid) is not int or pid <= 1:
        raise RecordError('Invalid provider process.')
    try:
        (pathlib.Path(proc) / str(pid)).stat()
    except (FileNotFoundError, ProcessLookupError):
        if not stat.S_ISDIR(pathlib.Path(proc).stat().st_mode):
            raise RecordError('The provider process inventory is unavailable.') from None
        return None
    first = process_stat(pid, proc=proc)
    launcher = pathlib.Path(agent_executable('claude'))
    expected = launcher.stat()
    actual = (pathlib.Path(proc) / str(pid) / 'exe').stat()
    if (actual.st_dev, actual.st_ino) != (expected.st_dev, expected.st_ino):
        target = os.readlink(pathlib.Path(proc) / str(pid) / 'exe')
        installed = pathlib.Path(target)
        if target.endswith(' (deleted)') or installed.parent != launcher.resolve(strict=True).parent:
            raise RecordError('The native provider executable is not an installed Claude version.')
        expected = installed.lstat()
        if not stat.S_ISREG(expected.st_mode) or expected.st_uid != c.uidgid()[0]:
            raise RecordError('The installed Claude version is not an owner-owned regular file.')
    if ((actual.st_dev, actual.st_ino) != (expected.st_dev, expected.st_ino)
            or process_stat(pid, proc=proc) != first):
        raise RecordError('The exact native provider executable/process changed.')
    return {'pid': first['pid'], 'start_ticks': first['start_ticks']}


def provider_kernel_check(process: dict, worktree: str, main_pid: int) -> str | None:
    """Fixed installed host reader; verifies PID, PTY, exact Orca service cgroup, and worktree."""
    import om_orca_proc
    reason = 'provider_process_unreadable'
    try:
        if provider_process(process['pid']) != process:
            return 'provider_process_changed'
        reason = 'orca_ancestry_mismatch'
        if (process_stat(process['pid'], proc=om_orca_proc.PROC, include_session=True)['tty'] <= 0
                or not om_orca_proc.same_orca_service_group(process['pid'], main_pid)):
            return reason
        reason = 'provider_worktree_mismatch'
        if not provider_worktree(process['pid'], worktree):
            return reason
        reason = 'provider_process_recheck_failed'
        if (provider_process(process['pid']) != process
                or not om_orca_proc.same_orca_service_group(process['pid'], main_pid)):
            return reason
        return None
    except (OSError, ValueError, KeyError, TypeError, RecordError):
        return reason


def descendant(pid: int, ancestor: int, *, proc=pathlib.Path('/proc')) -> bool:
    if not ancestor or ancestor <= 1:
        return False
    cur, seen = int(pid), set()
    for _ in range(64):
        if cur == ancestor:
            return True
        if cur <= 1 or cur in seen:
            return False
        seen.add(cur)
        try:
            cur = process_stat(cur, proc=proc)['parent']
        except (FileNotFoundError, RecordError, OSError):
            return False
    return False


def provider_worktree(pid: int, worktree: str) -> bool:
    try:
        return os.readlink('/proc/' + str(pid) + '/cwd') == worktree
    except OSError:
        return False


def orca_pane_identity(
    read,
    terminal,
    *,
    expected_session=None,
    expected_agent=None,
    expected_worktree=None,
    expected_run=None,
    check_unique_objective=False,
):
    """Prove a live local agent pane's identity from Orca's own pane, agent-session, and Run records."""
    import om_agents

    if not isinstance(terminal, dict):
        raise RecordError('The Orca terminal record is missing.', reason='pane_dead')
    handle = terminal.get('handle')
    worktree = terminal.get('worktreePath')
    tab_id = terminal.get('tabId')
    leaf_id = terminal.get('leafId')
    agent = om_agents.normalize(terminal.get('agentIdentity'))
    if (not isinstance(handle, str) or not HANDLE.fullmatch(handle)
            or terminal.get('connected') is False or terminal.get('orphaned') is True
            or terminal.get('executionHostId') != 'local'
            or not isinstance(terminal.get('incarnationId'), str) or not terminal['incarnationId']
            or not isinstance(worktree, str) or not worktree
            or not isinstance(tab_id, str) or not tab_id
            or not isinstance(leaf_id, str) or not leaf_id
            or not agent):
        raise RecordError('The Orca terminal record does not prove a live local agent pane.', reason='pane_dead')
    if expected_agent is not None and agent != om_agents.normalize(expected_agent):
        raise RecordError('The live Orca pane agent differs from the expected agent.', reason='agent_mismatch')
    if expected_worktree is not None and worktree != expected_worktree:
        raise RecordError('The live Orca pane worktree differs from the expected worktree.', reason='worktree_mismatch')

    pane_key = f'{tab_id}:{leaf_id}'
    listed = read('agent', 'list')
    if not isinstance(listed, dict) or listed.get('ok') is not True:
        raise RecordError('Orca did not return the local agent session list.', reason='orca_unavailable')
    result = listed.get('result')
    if not isinstance(result, dict) or result.get('truncated') is True or not isinstance(result.get('agents'), list):
        raise RecordError('Orca returned an incomplete local agent session list.', reason='orca_unavailable')
    local_terms = [
        row for row in result['agents']
        if isinstance(row, dict) and row.get('kind') == 'terminal' and row.get('hostId', 'local') == 'local'
    ]
    pane_rows = [row for row in local_terms if row.get('paneKey') == pane_key]
    if len(pane_rows) != 1:
        reason = 'no_session' if not pane_rows else 'ambiguous'
        raise RecordError('Orca does not prove a unique live agent session for this pane.', reason=reason)
    row = pane_rows[0]
    session_id = row.get('orcaSessionId')
    if not isinstance(session_id, str) or not UUID_RE.fullmatch(session_id):
        raise RecordError('Orca reported an invalid agent session ID for this pane.', reason='no_session')
    if om_agents.normalize(row.get('agent')) != agent:
        raise RecordError('Orca agent session record disagrees with the terminal agent.', reason='agent_mismatch')
    row_wt = row.get('worktreeId')
    if isinstance(row_wt, str) and row_wt:
        term_wt_id = terminal.get('worktreeId')
        if isinstance(term_wt_id, str) and term_wt_id and row_wt != term_wt_id:
            raise RecordError('Orca agent session worktree differs from the terminal worktree.', reason='worktree_mismatch')
        if '::' in row_wt and row_wt.partition('::')[2] != worktree:
            raise RecordError('Orca agent session worktree path differs from the terminal worktree.', reason='worktree_mismatch')
    if expected_session is not None and session_id != expected_session:
        raise RecordError('The live Orca session differs from the protected actor.', reason='foreign_uuid')

    same_session = [item for item in local_terms if item.get('orcaSessionId') == session_id]
    if len(same_session) != 1:
        raise RecordError('A second live pane shares this Orca conversation session.', reason='duplicate_session')

    if expected_run is not None:
        shown = read('orchestration', 'run-show', '--id', expected_run)
        run = (shown.get('result') or {}).get('run') if isinstance(shown, dict) and shown.get('ok') is True else None
        if not isinstance(run, dict) or (run.get('id'), run.get('coordinator_handle')) != (expected_run, handle):
            raise RecordError('The Orca Run does not name this live terminal as coordinator.', reason='run_mismatch')
        if check_unique_objective:
            tlist = read('terminal', 'list', '--limit', '1000')
            tresult = tlist.get('result') if isinstance(tlist, dict) and tlist.get('ok') is True else None
            if (not isinstance(tresult, dict) or tresult.get('truncated') is True
                    or not isinstance(tresult.get('terminals'), list)):
                raise RecordError('Orca did not return a complete local terminal list.', reason='orca_unavailable')
            other_agents = [
                item for item in tresult['terminals']
                if (isinstance(item, dict) and item.get('handle') != handle
                    and item.get('worktreePath') == worktree
                    and item.get('executionHostId', 'local') == 'local'
                    and item.get('connected') is True and item.get('orphaned') is not True
                    and om_agents.normalize(item.get('agentIdentity')))
            ]
            if other_agents:
                wlist = read('orchestration', 'worker-list', '--run', expected_run)
                wresult = wlist.get('result') if isinstance(wlist, dict) and wlist.get('ok') is True else None
                workers = wresult.get('workers') if isinstance(wresult, dict) else None
                page = wresult.get('page') if isinstance(wresult, dict) else None
                if (not isinstance(workers, list)
                        or wresult.get('truncated') is True
                        or wresult.get('partialHostErrors')
                        or (isinstance(page, dict) and (page.get('hasMore') is True or page.get('nextCursor')))):
                    raise RecordError('Orca did not return a complete supervised worker list for this Run.',
                                      reason='orca_unavailable')
                active_workers = {
                    w.get('agentTerminalHandle') for w in workers
                    if isinstance(w, dict) and w.get('terminalState') == 'active'
                    and isinstance(w.get('agentTerminalHandle'), str)
                }
                if any(item.get('handle') not in active_workers for item in other_agents):
                    raise RecordError('A second live agent pane exists in this objective worktree.', reason='duplicate_objective')

    return {
        'handle': handle,
        'agent': agent,
        'session': session_id,
        'worktree': worktree,
        'pane_key': pane_key,
        **({'run': expected_run} if expected_run is not None else {}),
    }


def claude_orca_pid_before(deadline: float) -> int | None:
    remaining = deadline - time.monotonic()
    if remaining < 0.001:
        return None
    rc, out = c.capture(['/usr/bin/systemctl', 'show', 'orca-serve.service', '-p', 'MainPID', '--value'],
                        timeout=min(5, remaining), stdin=subprocess.DEVNULL)
    return int(out) if rc == 0 and out.isdecimal() and time.monotonic() < deadline else None


def orca_service_group_before(deadline: float) -> tuple[int, str] | None:
    """(MainPID, ControlGroup) of active orca-serve.service within deadline, or None."""
    import om_orca_proc
    remaining = deadline - time.monotonic()
    if remaining < 0.001:
        return None
    service = om_orca_proc.orca_service_group(deadline)
    return service if service is not None and time.monotonic() < deadline else None


def in_orca_service(pid: int, control_group: str, *, proc=pathlib.Path('/proc')) -> bool:
    """Exact v2 ControlGroup membership in orca-serve.service (refuses child/outside/unreadable)."""
    import om_orca_proc
    return om_orca_proc.in_orca_service_group(int(pid), control_group, proc=proc)


# ---------- Lean Native Adapter & Idempotent Role Lifecycle ----------

class Native:
    """Thin Orca wrapper for standing role start/status/park/retire/switch."""

    def __init__(self, project: str = 'os', *, orca_fn=None):
        self.project = project
        self._orca_fn = orca_fn
        self.route_observed_at = None

    def orca(self, *words: str, write: bool = False, timeout: float = 30) -> dict:
        if self._orca_fn is not None:
            return self._orca_fn(*words, write=write, timeout=timeout)
        from om_admin_fam_pod import ORCA, Native as PodNative, parse_orca

        native = PodNative(self.project)
        if not write or words[:2] not in (('orchestration', 'run-use'), ('orchestration', 'run-create')):
            return native.orca(*words, write=write, timeout=timeout)
        # Keep Orca's recovery identity through the existing confined transport. The generic
        # parser intentionally drops error details, including the request UUID.
        rc, out, err = c.orca_run(lambda argv: native.call(argv, write=True, timeout=timeout), ORCA, words)
        reply = parse_orca(rc, out, err, orchestration=True)
        if not reply['ok'] and reply['code'] in _RUN_UNKNOWN_CODES:
            try:
                envelope = json.loads(out)
                data = envelope['error']['data']
                recovery = data['recovery']
                request = data['orchestrationRequestId']
                if (isinstance(request, str) and UUID_RE.fullmatch(request)
                        and recovery['orchestrationRequestId'] == request
                        and recovery['disposition'] in ('outcome_unknown', 'in_progress')):
                    reply['run_request'] = request
            except (ValueError, KeyError, TypeError, RecursionError):
                pass
        return reply

    def claude_route(self, context: dict):
        """Read passive Claude statusLine JSON for an Analyst/role process."""
        if not isinstance(context, dict):
            return None, None, None
        project = context.get('project')
        nonce = context.get('status_nonce')
        task = context.get('status_task') or 'lead'
        if not project or not nonce:
            return None, None, None
        try:
            path = status_path(project, nonce, task)
            data = st.read_json(path)
        except (RecordError, OSError, ValueError, st.StoreError):
            return None, None, None
        model = data.get('model')
        effort = data.get('effort') or 'high'
        self.route_observed_at = data.get('observed_at')
        if not isinstance(model, str) or not model:
            return None, None, None
        return {'agent': 'claude', 'model': model, 'effort': effort}, data.get('session_id'), context.get('analyst_process')

    def terminal_live(self, handle: str | None) -> dict | None:
        if not handle:
            return None
        reply = self.orca('terminal', 'show', '--terminal', handle)
        term = (reply.get('result') or {}).get('terminal') if reply.get('ok') else None
        if isinstance(term, dict) and term.get('handle') == handle and term.get('connected') is True:
            return term
        return None

    def apply_sidebar_name(self, row: dict, *, status: str = 'in-progress', comment: str = '',
                           name_only: bool = False) -> list:
        import om_orca_names
        seat = 'director' if row.get('role') == 'director' else 'lead'
        route = admitted_route(row)
        meta = om_orca_names.seat_metadata(seat, model=route['model'], effort=route['effort'], status=status,
                                           comment=comment, repo=row.get('project'))
        if name_only:
            meta.update(comment=None, board_status=None)

        def write(*words):
            reply = self.orca(*words, write=True)
            if not isinstance(reply, dict) or reply.get('ok') is not True:
                raise ValueError('Orca refused ' + ' '.join(words[:2]) + '.')
            return reply
        # A parked or retired role's tab is already closed: only its worktree is named.
        terminal = row.get('terminal') if row.get('state') == 'running' else None
        if name_only and terminal is None:      # Each recovery pass comes here: write the name only when it differs.
            shown = self.orca('worktree', 'show', '--worktree', 'path:' + row['worktree'])
            tree = (shown.get('result') or {}).get('worktree') if isinstance(shown, dict) and shown.get('ok') is True else None
            if isinstance(tree, dict) and tree.get('displayName') == meta['display_name']:
                return []
        return om_orca_names.apply(row['worktree'], meta, terminal=terminal, orca=write)

    def _lead_parent_plan(self, row: dict, *, allow_director_move: bool = False, trees=None) -> tuple[str, tuple[str, ...], str]:
        project = row.get('project')
        if row.get('role') != 'lead' or row.get('worktree') != placement('lead', project)['worktree']:
            raise ValueError('Only a lead in its reserved worktree is parented.')
        proj_dir = str(c.HOME / 'worktrees' / project / 'director') if project and project != 'os' else None
        if trees is None and proj_dir and not os.path.lexists(proj_dir):
            probe = self.orca('worktree', 'show', '--worktree', 'path:' + proj_dir)
            wt = (probe.get('result') or {}).get('worktree') if isinstance(probe, dict) and probe.get('ok') is True else None
            if _complete_local_worktree_for_path(wt, proj_dir):
                trees = [wt]
            elif _is_selector_not_found(probe):
                trees = []
            else:
                raise ValueError(f'Orca did not prove whether {project} Director exists.')
        target_path = lead_parent(project, trees=trees).removeprefix('path:')
        global_dir = placement('director')['worktree']
        replaceable = ()
        if allow_director_move and proj_dir:
            replaceable = (global_dir if target_path == proj_dir else proj_dir,)
        label = '★ Director' if target_path == global_dir else f'{project} Director'
        return target_path, replaceable, label

    def apply_lead_parent(self, row: dict, *, allow_director_move: bool = False, trees=None) -> str:
        """Parent a lead's Orca worktree under `lead_parent(project)`, proved by exact native readback.

        Orca parents across repositories on one host. Both worktrees must be exact local non-main rows with an
        instance. Reconcile moves only between ★ Director and a verified project Director; any other parent stays."""
        target_path, replaceable, _label = self._lead_parent_plan(
            row, allow_director_move=allow_director_move, trees=trees)
        return self.apply_missing_parent(row['worktree'], target_path, replaceable_parent_paths=replaceable)

    def preview_lead_parent(self, row: dict, *, allow_director_move: bool = False, trees=None) -> dict | None:
        """Read-only preview of `apply_lead_parent`: planned move details, or None when already parented."""
        target_path, replaceable, label = self._lead_parent_plan(
            row, allow_director_move=allow_director_move, trees=trees)
        state = self.apply_missing_parent(row['worktree'], target_path, replaceable_parent_paths=replaceable,
                                          preview=True)
        if state != 'set':
            return None
        return {
            'lead': f"{row.get('project')} lead",
            'worktree': row['worktree'],
            'parent': label,
            'parent_worktree': target_path,
        }

    def set_dev_lead_place(self, runtime, worktree, order):
        from om_orca_names import set_dev_lead_place
        return set_dev_lead_place(runtime, worktree, order)

    def apply_missing_parent(self, child_path: str, parent_path: str, *, child_id=None, child_instance=None,
                             replaceable_parent_paths=(), preview: bool = False) -> str:
        """Set an absent parent (or move between verified Director parents), checking native identities and lineage."""
        from om_admin_fam_pod import _reply_runtime

        def shown(selector: str, path: str | None = None) -> tuple[dict, str | None]:
            reply = self.orca('worktree', 'show', '--worktree', selector)
            wt = (reply.get('result') or {}).get('worktree') if isinstance(reply, dict) and reply.get('ok') is True else None
            if (not isinstance(wt, dict) or (path is not None and wt.get('path') != path)
                    or wt.get('hostId') != 'local' or wt.get('isMainWorktree') is not False
                    or wt.get('isArchived') is True
                    or not isinstance(wt.get('id'), str) or not wt['id']
                    or not isinstance(wt.get('instanceId'), str) or not wt['instanceId']):
                raise ValueError('Orca did not prove the exact local worktree ' + selector + '.')
            return wt, _reply_runtime(reply)

        def lineage(wt: dict):
            flat = wt.get('lineage') if isinstance(wt.get('lineage'), dict) else {}
            ws = wt.get('workspaceLineage') if isinstance(wt.get('workspaceLineage'), dict) else {}
            native = tuple(flat.get(k) for k in ('worktreeId', 'worktreeInstanceId', 'parentWorktreeId',
                                                 'parentWorktreeInstanceId'))
            keyed = (str(ws.get('childWorkspaceKey') or '').removeprefix('worktree:'), ws.get('childInstanceId'),
                     str(ws.get('parentWorkspaceKey') or '').removeprefix('worktree:'), ws.get('parentInstanceId'))
            return (native if native == keyed
                    and wt.get('parentWorktreeId') == native[2]
                    and wt.get('parentWorktreeInstanceId') in (None, native[3]) else None)

        def parent_state(wt: dict):
            return (wt.get('parentWorktreeId'), wt.get('parentWorktreeInstanceId'),
                    wt.get('parentHostId'), wt.get('lineage'), wt.get('workspaceLineage'))

        def path_proved_absent(path: str) -> tuple[bool, str | None]:
            try:
                os.lstat(path)
                return False, None
            except FileNotFoundError:
                return True, None
            except OSError as exc:
                return False, type(exc).__name__

        def saved_parent_id(wt: dict) -> str | None:
            raw_flat, raw_ws = wt.get('lineage'), wt.get('workspaceLineage')
            if (raw_flat is not None and not isinstance(raw_flat, dict)) or (raw_ws is not None and not isinstance(raw_ws, dict)):
                return None
            flat, ws = raw_flat or {}, raw_ws or {}
            if any(src.get('parentHostId') not in (None, 'local') for src in (wt, flat, ws)):
                return None
            candidates = []
            for raw in (wt.get('parentWorktreeId'), flat.get('parentWorktreeId')):
                if raw in (None, ''):
                    continue
                if not isinstance(raw, str):
                    return None
                candidates.append(raw)
            ws_key = ws.get('parentWorkspaceKey')
            if ws_key not in (None, ''):
                if not isinstance(ws_key, str) or not ws_key.startswith('worktree:'):
                    return None
                ws_id = ws_key.removeprefix('worktree:')
                if not ws_id:
                    return None
                candidates.append(ws_id)
            return candidates[0] if candidates and len(set(candidates)) == 1 else None

        def saved_parent_local_path(pid: str) -> str | None:
            repo_part, sep, path_part = pid.partition('::')
            if (sep != '::' or not repo_part or '/' in repo_part or any(ch.isspace() for ch in repo_part)
                    or not path_part.startswith('/') or path_part == '/' or '\x00' in path_part
                    or '..' in pathlib.PurePosixPath(path_part).parts):
                return None
            return path_part

        def not_found_selector(reply) -> str | None:
            if not _is_selector_not_found(reply):
                return None
            sel = reply.get('selector')
            if isinstance(sel, str) and sel:
                return sel
            err = reply.get('error')
            data = err.get('data') if isinstance(err, dict) else None
            sel = data.get('selector') if isinstance(data, dict) else None
            return sel if isinstance(sel, str) and sel else None

        parent, parent_runtime = shown('path:' + parent_path, parent_path)
        child, child_runtime = shown('path:' + child_path, child_path)
        if parent_runtime and child_runtime and parent_runtime != child_runtime:
            raise ValueError('Orca runtime changed while reading parent and child worktrees.')
        if ((child_id is not None and child['id'] != child_id)
                or (child_instance is not None and child['instanceId'] != child_instance)):
            raise ValueError('Orca lists a different worktree at the recorded path.')
        expected = (child['id'], child['instanceId'], parent['id'], parent['instanceId'])
        cur_lineage = lineage(child)
        if cur_lineage == expected:
            return 'kept'
        dead_parent_path = None
        if (child.get('parentWorktreeId') is not None or child.get('parentWorktreeInstanceId') is not None
                or child.get('lineage') or child.get('workspaceLineage')):
            allowed = False
            if replaceable_parent_paths and cur_lineage is not None and cur_lineage[:2] == (child['id'], child['instanceId']):
                for old_path in replaceable_parent_paths:
                    old_reply = self.orca('worktree', 'show', '--worktree', 'path:' + old_path)
                    old_wt = (old_reply.get('result') or {}).get('worktree') if isinstance(old_reply, dict) and old_reply.get('ok') is True else None
                    if (_complete_local_worktree_for_path(old_wt, old_path)
                            and old_wt['isMainWorktree'] is False and old_wt.get('isArchived') is not True
                            and cur_lineage[2:] == (old_wt['id'], old_wt['instanceId'])):
                        allowed = True
                        break
            if not allowed:
                dead_id = saved_parent_id(child)
                if not dead_id:
                    raise ValueError('The saved Orca parent could not be proved absent (unreadable parent lineage or non-local host).')
                dead_sel = 'id:' + dead_id
                dead_reply = self.orca('worktree', 'show', '--worktree', dead_sel)
                if isinstance(dead_reply, dict) and dead_reply.get('ok') is True:
                    raise ValueError('The worktree has another Orca parent.')
                if not child_runtime:
                    raise ValueError('The saved Orca parent could not be proved absent (Orca runtime unverified).')
                if _reply_runtime(dead_reply) != child_runtime:
                    raise ValueError('The saved Orca parent could not be proved absent (Orca runtime mismatch or unreadable).')
                if not_found_selector(dead_reply) != dead_sel:
                    err = dead_reply.get('error') if isinstance(dead_reply, dict) else None
                    code = err.get('code') if isinstance(err, dict) else (dead_reply.get('code') if isinstance(dead_reply, dict) else None)
                    raise ValueError(f'The saved Orca parent could not be proved absent ({code or "selector_mismatch"}).')
                candidate_path = saved_parent_local_path(dead_id)
                if not candidate_path:
                    raise ValueError('The saved Orca parent could not be proved absent (unreadable local parent path).')
                disk_absent, disk_err = path_proved_absent(candidate_path)
                if disk_err is not None:
                    raise ValueError(f'The saved Orca parent could not be proved absent (disk check failed: {disk_err}).')
                if not disk_absent:
                    raise ValueError('The saved Orca parent could not be proved absent (its folder still exists).')
                dead_parent_path = candidate_path
        if preview:
            return 'set'
        # Orca has no conditional set, so another writer can still act between this last read and the set.
        fresh_child, fresh_runtime = shown('id:' + child['id'], child_path)
        if fresh_child['id'] != child['id'] or fresh_child['instanceId'] != child['instanceId']:
            raise ValueError('Orca lists a different worktree at the recorded path.')
        if fresh_runtime != child_runtime:
            raise ValueError('Orca runtime changed before the parent update.')
        if parent_state(fresh_child) != parent_state(child):
            raise ValueError('The worktree parent changed before update.')
        if dead_parent_path is not None:
            still_absent, disk_err = path_proved_absent(dead_parent_path)
            if not still_absent:
                reason = f'disk check failed: {disk_err}' if disk_err else 'its folder exists again'
                raise ValueError(f'The saved Orca parent could not be proved absent ({reason}).')
        reply = self.orca('worktree', 'set', '--worktree', 'id:' + child['id'],
                          '--parent-worktree', 'id:' + parent['id'], write=True)
        if not isinstance(reply, dict) or reply.get('ok') is not True:
            raise ValueError('Orca refused the parent.')
        if lineage(shown('id:' + child['id'], child_path)[0]) != expected:
            raise ValueError('Orca readback does not show the expected parent.')
        return 'set'


def default_route(role: str, project: str | None = None) -> dict:
    """Locked Option A standing-seat default route (never uses agy-claude pool)."""
    if role == 'lead':
        return dict(ROUTES['lead'] if project in OPUS_LEAD_REPOS else SMALL_REPO_LEAD_ROUTE)
    return dict(ROUTES.get(role, ROUTES['director']))


def _route_from_options(role: str, *, project: str | None = None, agent=None, model=None, effort=None, existing=None) -> dict:
    base = admitted_route(existing) if existing else default_route(role, project)
    chosen_agent = om_agents.normalize(agent) if agent else base['agent']
    if (model is not None or effort is not None) and _refuses_lead_agent(role, chosen_agent):
        raise RoleProblem('failed', 'lead_agent', LEAD_AGENT_REFUSAL)
    if chosen_agent not in SUPPORTED_AGENTS:
        raise RoleProblem('failed', 'invalid_agent', 'Unsupported agent: ' + str(agent))
    if chosen_agent == 'antigravity' and role in ACTIVE_ROLES:
        raise RoleProblem(
            'failed', 'mcp_scope_unenforceable',
            'Antigravity standing roles cannot enforce HQ-2 MCP scoping flags yet; use Claude or Codex.',
        )
    chosen_model = model or (base['model'] if chosen_agent == base['agent'] else {
        'claude': default_route(role, project)['model'],
        'codex': 'gpt-6.2-sol',
        'antigravity': 'gemini-4-neon-high',
    }[chosen_agent])
    if not isinstance(chosen_model, str) or not MODEL_NAME.fullmatch(chosen_model):
        raise RoleProblem('failed', 'invalid_model', 'Invalid model name.')
    chosen_effort = effort or base.get('effort') or 'high'
    if chosen_effort not in FOOTER_EFFORTS:
        raise RoleProblem('failed', 'invalid_effort', 'Invalid effort: ' + str(effort))
    return {'agent': chosen_agent, 'model': chosen_model, 'effort': chosen_effort}


def _refuses_lead_agent(role, agent):
    return role == 'lead' and agent is not None and om_agents.normalize(agent) != 'claude'


_RUN_UNKNOWN_CODES = frozenset({'runtime_unavailable', 'remote_runtime_unavailable', 'runtime_timeout',
                                'invalid_runtime_response', 'delivery_in_progress'})
_ENDED_RUN_STATES = frozenset({'completed', 'cancelled', 'canceled', 'ended', 'failed', 'closed', 'retired'})
_ENDED_RUN_STAMPS = ('ended_at', 'endedAt', 'closed_at', 'closedAt', 'retired_at', 'retiredAt')


def _role_dispatch(orca, words, launch, **options):
    """Carry a pending launch through every write check. Only the last hop builds the grant."""
    if launch is not None:
        if getattr(orca, 'checks_writes', False) is True:
            return orca(*words, launch=launch, **options)
        trust = _lead_trust_args(launch)
        if trust:
            index = words.index('--command' if words[:2] == ('terminal', 'create') else '--text') + 1
            command = words[index] + ' ' + shlex.join(trust)
            words = (*words[:index], command, *words[index+1:])
    return orca(*words, **options)


def _local_role_call(adapter, *words, write=False, guard=None, launch=None):
    from om_hermes_broker import Refusal as BrokerRefusal
    from om_peer import Refusal as PeerRefusal

    timeout = 30 if write and not guard else 5
    with guard() if guard else contextlib.nullcontext():
        try:
            reply = _role_dispatch(adapter.orca, (*words, '--environment', 'local'), launch,
                                   write=write, timeout=timeout)
        except (OSError, ValueError, st.StoreError, subprocess.TimeoutExpired, BrokerRefusal, PeerRefusal):
            return {}
    return reply if isinstance(reply, dict) else {}


def _native_field(reply, field):
    result = reply.get('result') if reply.get('ok') is True else None
    return result.get(field) if isinstance(result, dict) else None


def _extract_run_id(reply: dict | None) -> str | None:
    if not isinstance(reply, dict) or reply.get('ok') is not True:
        return None
    result = reply.get('result')
    if not isinstance(result, dict):
        return None
    run = result.get('run')
    run_id = run.get('id') if isinstance(run, dict) else result.get('id')
    return run_id if isinstance(run_id, str) and RUN.fullmatch(run_id) else None


_RETIRED_RUN_MESSAGE = (
    'The retained Run is retired or ended. Inspect the seat and reconcile or retire it before starting a new one.'
)


def _is_ended_run(run) -> bool:
    return (isinstance(run, dict)
            and (any(str(run.get(key)).lower() in _ENDED_RUN_STATES for key in ('state', 'status'))
                 or any(run.get(key) for key in _ENDED_RUN_STAMPS)))


def _role_run_binding(run, run_id):
    if (not isinstance(run, dict) or run.get('id') != run_id or 'coordinator_handle' not in run
            or type(run.get('legacy')) not in (int, bool) or run['legacy'] != 0
            or type(run.get('consumer_generation')) is not int or run['consumer_generation'] < 0
            or _is_ended_run(run)):
        return None
    holder = run['coordinator_handle']
    if holder is not None and not (isinstance(holder, str) and HANDLE.fullmatch(holder)):
        return None
    if holder is None and any(run.get(key) for key in ('coordinator_pane_key', 'coordinator_orca_session_id')):
        return None
    return holder, run['consumer_generation']


def _exact_role_pane(pane, record):
    return (isinstance(pane, dict) and pane.get('handle') == record.get('terminal')
            and isinstance(record.get('incarnation'), str) and bool(record['incarnation'])
            and pane.get('incarnationId') == record['incarnation']
            and pane.get('worktreePath') == record['worktree'] and pane.get('executionHostId') == 'local')


def _foreign_run_holder(holder, recorded_handle):
    if holder is not None and holder != recorded_handle:
        return f'Another tab ({holder}) holds the retained Run.'
    return None


def _retained_run(adapter, record, *, runtime=None, outgoing=False, replacement=None, bring_back=False,
                  exit_proof=None, vanished_exit=False, allow_forward_generation=False,
                  expected_generation=None, released=False, allow_untagged_missing=False):
    """Read the retained Run. With `released`, the holder's tab is proven closed: Orca then frees the Run and raises
    its generation, so a later generation is accepted while nobody holds the Run (#1287). With
    `allow_untagged_missing`, a `run_not_found` reply without `_meta` is accepted only when complete terminal
    inventories read before and after it name the exact same runtime (#524)."""
    from om_admin_fam_pod import _reply_runtime

    run_id = record.get('run')
    if not isinstance(run_id, str) or not RUN.fullmatch(run_id):
        raise RoleProblem('held', 'run_unverified', 'The role has no valid retained Run ID.')
    before_rows = None
    before_rt = None
    if allow_untagged_missing:
        try:
            before_rows, before_rt = _rebind_inventory(adapter, runtime)
        except RoleProblem as problem:
            if problem.code == 'rebind_runtime_changed':
                raise RoleProblem('held', 'rebind_runtime_changed',
                                  'The Orca runtime changed between reads; send the same request again.') from None
            raise
    reply = _local_role_call(adapter, 'orchestration', 'run-show', '--id', run_id)
    observed = _reply_runtime(reply)
    missing = reply.get('ok') is False and reply.get('outage') is not True and reply.get('code') == 'run_not_found'
    if allow_untagged_missing and missing:
        if '_meta' in reply and observed != before_rt:
            raise RoleProblem('held', 'rebind_runtime_changed' if observed else 'run_runtime_unverified',
                              'The Orca runtime changed between reads; send the same request again.')
        try:
            rows, observed = _rebind_inventory(adapter, before_rt)
        except RoleProblem as problem:
            if problem.code == 'rebind_runtime_changed':
                raise RoleProblem('held', 'rebind_runtime_changed',
                                  'The Orca runtime changed between reads; send the same request again.') from None
            raise
        binding = None
    else:
        if not observed or (runtime is not None and observed != runtime):
            msg = ('The Orca runtime changed between reads; send the same request again.'
                   if allow_untagged_missing and observed and runtime is not None and observed != runtime
                   else 'Orca did not prove the Run and terminal inventory runtime.')
            raise RoleProblem('held', 'run_runtime_unverified', msg)
        if allow_untagged_missing and observed != before_rt:
            raise RoleProblem('held', 'rebind_runtime_changed',
                              'The Orca runtime changed between reads; send the same request again.')
        run_obj = _native_field(reply, 'run')
        binding = _role_run_binding(run_obj, run_id)
        if binding is None and not missing:
            if _is_ended_run(run_obj):
                raise RoleProblem('held', 'run_unverified', _RETIRED_RUN_MESSAGE)
            raise RoleProblem('held', 'run_unverified', 'Orca did not prove an active Run, its holder and its generation.')
        try:
            rows, _ = _rebind_inventory(adapter, observed)
        except RoleProblem as problem:
            if allow_untagged_missing and problem.code == 'rebind_runtime_changed':
                raise RoleProblem('held', 'rebind_runtime_changed',
                                  'The Orca runtime changed between reads; send the same request again.') from None
            raise
    old = record.get('terminal')
    inventories = (before_rows, rows) if before_rows is not None else (rows,)
    for inv in inventories:
        inv_pane = inv.get(old)
        if (inv_pane is not None and (not _exact_role_pane(inv_pane, record) or (inv_pane['connected'] and not outgoing))
                or any(row['connected'] and row['worktreePath'] == record['worktree']
                       and row['handle'] not in (old, (replacement or {}).get('terminal')) for row in inv.values())):
            raise RoleProblem('held', 'role_pane_conflict', 'A live or unproved pane occupies the role or its previous handle.')
    pane = rows.get(old)
    if bring_back:
        _bring_back_exit(adapter, runtime=observed, record=record, pane=pane, exit_proof=exit_proof,
                         vanished_exit=vanished_exit)
    if replacement is not None:
        new = rows.get(replacement['terminal'])
        if not _exact_role_pane(new, replacement) or new.get('connected') is not True:
            raise RoleProblem('held', 'role_pane_unverified', 'Orca did not prove the new role pane before Run use.')
    if missing:
        return observed, None
    holder, generation = binding
    if expected_generation is not None:
        expected = expected_generation if isinstance(expected_generation, tuple) else (expected_generation,)
        if type(generation) is not int or generation not in expected:
            raise RoleProblem('held', 'run_generation_changed', 'The retained Run generation changed.')
    elif 'run_generation' in record:
        saved_gen = record['run_generation']
        if (type(saved_gen) is not int or type(generation) is not int
                or (generation < saved_gen if allow_forward_generation or (released and holder is None)
                    else generation != saved_gen)):
            raise RoleProblem('held', 'run_generation_changed', 'The retained Run generation changed.')
    if conflict := _foreign_run_holder(holder, old):
        raise RoleProblem('held', 'run_holder_unverified', conflict)
    if holder is not None and (not isinstance(record.get('incarnation'), str)
                               or not record['incarnation'] or (pane is not None and not (outgoing or bring_back))):
        raise RoleProblem('held', 'run_holder_unverified', 'Orca did not prove the previous Run holder absent.')
    return observed, binding


@contextlib.contextmanager
def _unsettled_role_effect():
    from om_hermes_broker import Refusal as BrokerRefusal
    from om_peer import Refusal as PeerRefusal

    try:
        yield
    except RoleProblem as problem:
        raise RoleProblem('unknown', problem.code, problem.message) from None
    except (BrokerRefusal, PeerRefusal, OSError, ValueError, st.StoreError, subprocess.TimeoutExpired):
        raise RoleProblem('unknown', 'role_effect_unavailable',
                          'The native effect or protected role record could not be verified.') from None


def _run_matches(run, run_id, binding, pane_key):
    return (_role_run_binding(run, run_id) == binding
            and (pane_key is None or run.get('coordinator_pane_key') in (None, pane_key)))


def _confirm_role_run(adapter, runtime, run_id, binding, pane_key=None, *, code='run_use_unverified',
                      message='The retained Run and exact new pane did not survive readback.'):
    shown, _ = _rebind_read(adapter, 'orchestration', 'run-show', '--id', run_id, runtime=runtime)
    current, _ = _rebind_read(adapter, 'orchestration', 'run-current', '--from', binding[0], runtime=runtime)
    if not all(_run_matches(reply.get('run'), run_id, binding, pane_key) for reply in (shown, current)):
        raise RoleProblem('unknown', code, message)


def _bind_run(adapter, existing, draft, snapshot, remember, *, guard=None, dispatching=None, pane_key=None,
              exit_proof=None, vanished_exit=False):
    """Bind the retained Run to the new pane. `dispatching` records inside the guard that Run use is being sent."""
    from om_admin_fam_pod import _reply_runtime

    runtime, previous = snapshot
    run_id, terminal = existing['run'], draft['terminal']
    current_words = ('orchestration', 'run-current', '--from', terminal)
    current, _ = _rebind_read(adapter, *current_words, runtime=runtime)
    if 'run' not in current or current['run'] is not None:
        raise RoleProblem('held', 'run_conflict', 'The new pane already has a Run binding or its binding is unreadable.')
    if _retained_run(adapter, existing, runtime=runtime, replacement=draft, bring_back=pane_key is not None,
                     exit_proof=exit_proof, vanished_exit=vanished_exit,
                     expected_generation=previous[1]) != snapshot:
        raise RoleProblem('held', 'run_binding_changed', 'The Run holder or generation changed before use.')

    def check_target():
        latest, _ = _rebind_read(adapter, *current_words, runtime=runtime)
        if 'run' not in latest or latest['run'] is not None:
            raise RoleProblem('held', 'run_conflict', 'The new pane joined a Run before the retained Run was bound.')

    def check_both_sides():
        # run-use has no condition of its own: it detaches whatever Run the pane is on and takes the Run from its
        # holder. So neither side may have moved while the other was read, and the pane is the last thing read.
        check_target()
        shown, _ = _rebind_read(adapter, 'orchestration', 'run-show', '--id', run_id, runtime=runtime)
        if _role_run_binding(shown.get('run'), run_id) != previous:
            raise RoleProblem('held', 'run_binding_changed', 'The Run holder or generation changed before use.')
        check_target()

    @contextlib.contextmanager
    def boundary():
        with guard():
            check_both_sides()
            if dispatching:
                dispatching()  # Only now: a preflight that held sent nothing, so its retry must send it.
            yield

    words = ('orchestration', 'run-use', '--id', run_id, '--from', terminal)
    if guard is None:
        check_both_sides()
    reply = _local_role_call(adapter, *words, write=True, guard=boundary if guard else None)
    expected = terminal, previous[1] + 1
    with _unsettled_role_effect():
        request = reply.get('run_request')
        if reply.get('ok') is not True and isinstance(request, str) and UUID_RE.fullmatch(request):
            remember(run_request=request)
            inspection = _local_role_call(adapter, 'orchestration', 'request-show', '--request', request)
            inspected = inspection.get('result')
            if (inspection.get('ok') is True and _reply_runtime(inspection) == runtime and isinstance(inspected, dict)
                    and inspected.get('requestId') == request and inspected.get('method') == 'orchestration.runUse'
                    and inspected.get('state') == 'completed'):
                reply = _local_role_call(adapter, *words, '--retry-request', request, write=True, guard=guard)

        if _reply_runtime(reply) != runtime or not _run_matches(_native_field(reply, 'run'), run_id, expected, pane_key):
            raise RoleProblem('unknown', 'run_use_unverified', 'Orca did not confirm Run use. The new pane is held for inspection.')
        remember(run_receipt={'terminal': terminal, 'generation': expected[1]})
        _confirm_role_run(adapter, runtime, run_id, expected, pane_key)
        rows, _ = _rebind_inventory(adapter, runtime)
        if not _exact_role_pane(rows.get(terminal), draft) or rows[terminal]['connected'] is not True:
            raise RoleProblem('unknown', 'run_use_unverified', 'The retained Run and exact new pane did not survive readback.')
    return expected[1]


def _create_replacement_run(adapter, existing, draft, runtime, remember, *, role, project, guard=None,
                            allow_untagged_missing=False, check_exit=False):
    from om_admin_fam_pod import _reply_runtime

    terminal = draft['terminal']
    current, _ = _rebind_read(adapter, 'orchestration', 'run-current', '--from', terminal, runtime=runtime)
    if 'run' not in current or current['run'] is not None:
        raise RoleProblem('held', 'run_conflict', 'The new pane already has a Run binding or its binding is unreadable.')
    if _retained_run(adapter, existing, runtime=runtime, replacement=draft, bring_back=check_exit,
                     allow_untagged_missing=allow_untagged_missing) != (runtime, None):
        raise RoleProblem('held', 'run_binding_changed',
                          'The retained Run appeared before replacement creation; send the same request again.'
                          if allow_untagged_missing
                          else 'The retained Run state changed before replacement creation.')

    words = ('orchestration', 'run-create', '--from', terminal, '--objective', label(role, project))
    reply = _local_role_call(adapter, *words, write=True, guard=guard)
    with _unsettled_role_effect():
        request = reply.get('run_request')
        if reply.get('ok') is not True and isinstance(request, str) and UUID_RE.fullmatch(request):
            remember(run_request=request)
            inspection = _local_role_call(adapter, 'orchestration', 'request-show', '--request', request)
            inspected = inspection.get('result')
            if (inspection.get('ok') is True and _reply_runtime(inspection) == runtime and isinstance(inspected, dict)
                    and inspected.get('requestId') == request and inspected.get('method') == 'orchestration.runCreate'
                    and inspected.get('state') == 'completed'):
                reply = _local_role_call(adapter, *words, '--retry-request', request, write=True, guard=guard)

        run_id = _extract_run_id(reply)
        binding = _role_run_binding(_native_field(reply, 'run'), run_id) if run_id else None
        if (_reply_runtime(reply) != runtime or binding is None or binding[0] != terminal
                or run_id == existing.get('run')):
            raise RoleProblem('unknown', 'run_create_unverified',
                              'Orca did not confirm creating a replacement Run. The new pane is held for inspection.')
        remember(run=run_id, run_receipt={'terminal': terminal, 'generation': binding[1]})
        _confirm_role_run(adapter, runtime, run_id, binding, code='run_create_unverified',
                          message='The replacement Run and exact new pane did not survive readback.')
        rows, _ = _rebind_inventory(adapter, runtime)
        if not _exact_role_pane(rows.get(terminal), draft) or rows[terminal]['connected'] is not True:
            raise RoleProblem('unknown', 'run_create_unverified',
                              'The replacement Run and exact new pane did not survive readback.')
    return run_id, binding[1]


def _result(action: str, role: str, project: str | None, record: dict | None, *,
            outcome: str = 'succeeded', code: str = 'ok', message: str = '',
            native_state: str = 'unknown', effective_route=None, observed_at=None) -> dict:
    return {
        'ok': outcome == 'succeeded',
        'outcome': outcome,
        'action': action,
        'role': role,
        'project': project or 'os',
        'code': code,
        'message': message,
        'native_state': native_state,
        'record': record,
        'effective_route': effective_route or (record.get('effective_route') if isinstance(record, dict) else None),
        'observed_at': observed_at or time.time(),
    }


def _rebind_hold(code, message, *, detail=None):
    return RoleProblem('held', 'rebind_' + code, message, detail=detail)


def _rebind_read(adapter, *words, runtime=None):
    from om_admin_fam_pod import _reply_runtime

    try:
        reply = adapter.orca(*words, '--environment', 'local', timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        raise _rebind_hold('native_unavailable', 'Orca did not answer the local read.') from None
    observed = _reply_runtime(reply)
    result = reply.get('result') if isinstance(reply, dict) and reply.get('ok') is True else None
    if not isinstance(result, dict) or not observed:
        raise _rebind_hold('native_unavailable', 'Orca did not prove the local read and runtime.')
    if runtime is not None and observed != runtime:
        raise _rebind_hold('runtime_changed', 'The Orca runtime changed during reconciliation.')
    return result, observed


def recovery_inventory(adapter, runtime=None):
    """A complete local inventory, retaining processless placeholders for close and split checks."""
    listing, runtime = _recovery_listing(adapter, runtime)
    return listing['terminals'], runtime


def _recovery_listing(adapter, runtime=None, *, only=None):
    """The whole list answer. With `only`, just that handle's row must be complete: another seat's tab may be starting.
    An incomplete page, or a row that does not name its tab, is refused either way."""
    from om_admin_fam_pod import inventory_handles, is_processless_disconnected_terminal

    result, runtime = _rebind_read(adapter, 'terminal', 'list', '--limit', '1000', runtime=runtime)
    try:
        rows = result.get('terminals')
        if only and isinstance(rows, list) and all(isinstance(row, dict) and row.get('tabId') for row in rows):
            named = [row if row.get('handle') == only else dict(row, incarnationId='starting') for row in rows]
            handles = inventory_handles(dict(result, terminals=named))
        else:
            handles = inventory_handles(result)
        if (len(handles) != len(rows) or any(not HANDLE.fullmatch(h) for h in handles)
                or any(only in (None, row['handle']) and (row.get('executionHostId') != 'local' or not row.get('worktreePath')
                        or type(row.get('connected')) is not bool or not row.get('worktreeId'))
                       and not is_processless_disconnected_terminal(row) for row in rows)):
            raise ValueError
    except ValueError:
        raise RoleProblem('held', 'terminal_list_incomplete', 'Orca did not prove a complete local inventory.') from None
    return result, runtime


def _owner_process_pins(proc, budget, *, user_manager=None, ssh_sessions=None):
    """Pin the owner's user manager and sshd sessions via the single broker helper when scanning live /proc."""
    if proc != pathlib.Path('/proc'):
        return user_manager, ssh_sessions
    import om_hermes_broker as broker

    deadline = time.monotonic() + min(1.0, budget.remaining())
    if user_manager is None:
        user_manager = broker._standing_user_manager(deadline, allow_owner=True)
    if ssh_sessions is None:
        ssh_sessions = broker._standing_ssh_sessions(deadline, allow_owner=True)
    return user_manager, ssh_sessions


def prove_tab_unused(pane, session, *, worktree=None, holder=None, proc=pathlib.Path('/proc'),
                     user_manager=None, ssh_sessions=None):
    """Hold unless no live owner process carries this tab's handle or pane key and `session` runs nowhere.

    Orca never looks for a process of a sleeping tab, so this reads /proc. A process that cannot be read counts as
    alive. Only a provider can hold the conversation (`runs_provider`). A seat without a stored one passes None. `holder`
    is the one process, by pid and start time, that may have it: the seat's own provider, live in its other pane."""
    from om_admin_fam_pod import LauncherScan
    from om_coordinator_launch import Refused

    handle, key = pane['handle'], f"{pane['tabId']}:{pane['leafId']}"
    for left in (2, 1, 0):  # On a busy host a process often ends while it is read. Only a complete census counts.
        try:
            entries = _scan_owner_processes(
                proc=proc, budget=LauncherScan(), session=session or handle, handle=handle,
                session_identities=_known_session_identities({'provider_session': session, 'worktree': worktree}),
                user_manager=user_manager, ssh_sessions=ssh_sessions)
            holders = {entry['row']['pid'] for entry in entries
                       if entry['holds_session'] and runs_provider(entry['path'], in_argv=entry['session_in_argv'])}
            break
        except (OSError, ValueError, KeyError, TypeError, RecordError, RoleProblem, Refused) as error:
            if not left:
                census = getattr(error, 'census', None)
                detail = f' ({census})' if census else ''
                raise RoleProblem('waiting', 'tab_process_unverified',
                                  f'Not every process could be read{detail}, so {handle} is not proved unused.') from error
    for entry in entries:
        seat = holder is not None and all(entry['row'][name] == holder[name] for name in ('pid', 'start_ticks'))
        named = entry['holds_handle'] or key in entry['pane_keys']
        if named and entry['row']['pid'] not in holders:
            try:
                named = not _idle_claude_service(entry['path'], entry['row'], session, proc=proc, budget=LauncherScan())
            except (OSError, ValueError, KeyError, TypeError, RecordError, RoleProblem, Refused):
                pass    # It counts as alive.
        if named or entry['row']['pid'] in holders and not seat:
            raise RoleProblem('waiting', 'tab_process_alive',
                              f"Process {entry['row']['pid']} still belongs to {handle} or its conversation.")


GONE_TERMINAL_CODES = ('terminal_handle_stale', 'terminal_not_found')


def _is_operator_close_pane(pane, handle) -> bool:
    """Whether Orca's own terminal row reports this exact local handle closed by hand."""
    cause = pane.get('exitCause') if isinstance(pane, dict) else None
    return (isinstance(handle, str) and bool(handle)
            and isinstance(pane, dict) and pane.get('handle') == handle
            and pane.get('orphaned') is True and pane.get('connected') is False
            and pane.get('writable') is False and pane.get('executionHostId') == 'local'
            and isinstance(cause, dict) and cause.get('kind') == 'operator_close')


def operator_closed_reason(pane, handle, *, incarnation=None, pane_key=None, session=None, worktree=None,
                           holder=None, require_incarnation=True, proc=pathlib.Path('/proc')) -> str | None:
    """None when Orca's own row proves this tab closed by hand with no live process; else why it held (#1370).

    Orca answers `terminal show` for a closed tab until its next start: orphaned, without its folder and tab ids. A tab
    that sleeps, crashed or lost its connection lacks one of these fields. Without the tab's own recorded incarnation
    and pane key, or while a process lives or cannot be read, nothing is proved."""
    if not _is_operator_close_pane(pane, handle):
        return f'Orca did not prove tab {handle} closed by hand.'
    missing = []
    if require_incarnation and (not isinstance(incarnation, str) or not incarnation):
        missing.append('incarnation')
    tab, sep, leaf = pane_key.partition(':') if isinstance(pane_key, str) else ('', '', '')
    if not sep or not tab or not leaf:
        missing.append('pane_key')
    if missing:
        facts = ' and '.join(missing)
        return f'The saved record is missing its recorded {facts} for closed tab {handle}.'
    if require_incarnation and pane.get('incarnationId') != incarnation:
        return f'Orca reported a different incarnation for closed tab {handle}.'
    try:
        prove_tab_unused({'handle': handle, 'tabId': tab, 'leafId': leaf}, session, worktree=worktree,
                         holder=holder, proc=proc)
    except RoleProblem as problem:
        return problem.message
    return None


def operator_closed(pane, handle, *, incarnation=None, pane_key=None, session=None, worktree=None,
                    holder=None, require_incarnation=True, proc=pathlib.Path('/proc')) -> bool:
    """Whether Orca's own row proves this tab closed by hand, with no live process of its handle or pane key."""
    return operator_closed_reason(
        pane, handle, incarnation=incarnation, pane_key=pane_key, session=session, worktree=worktree,
        holder=holder, require_incarnation=require_incarnation, proc=proc,
    ) is None


def tab_closed_reason(reply, runtime, handle, *, codes=GONE_TERMINAL_CODES, **facts) -> str | None:
    """None when this `terminal show` reply, from this Orca start, proves the tab closed (#1370); else why it held."""
    from om_admin_fam_pod import _reply_runtime

    if not runtime or not isinstance(reply, dict) or _reply_runtime(reply) != runtime:
        return f'Orca did not answer for tab {handle} on this runtime.'
    if reply.get('ok') is False:
        if reply.get('outage') is False and reply.get('code') in codes:
            return None
        return f'Orca did not prove tab {handle} gone.'
    return operator_closed_reason(_native_field(reply, 'terminal'), handle, **facts)


def tab_closed(reply, runtime, handle, *, codes=GONE_TERMINAL_CODES, **facts) -> bool:
    """Whether this `terminal show` reply, from this Orca start, proves the tab closed (#1370): its handle is
    unknown to Orca, or `operator_closed` holds."""
    return tab_closed_reason(reply, runtime, handle, codes=codes, **facts) is None


def close_dead_tab(adapter, pane, runtime, *, session, effect_check, proc=pathlib.Path('/proc'),
                   allow_woken=False, woken_out=None, live_seat=None, closed=None):
    """Close a seat's own old tab: asleep in list and show, the only saved pane of its tab, and proved unused.

    A tab that is just starting is never closed. While Orca starts it, `terminal list` calls it `unverifiable` and a
    sleeping one `exited`; `terminal show` says `unverifiable` for both. So the list is the very last read. Once its
    shell runs, the process proof finds it. `terminal close` takes a handle and no condition: a tab that wakes even
    after the last list is found by the process proof that runs once more after the close, and nothing is started.
    `closed` is told the handle as soon as Orca no longer lists it.

    A seat that is already live elsewhere passes `live_seat`: that pane's handle, and a function that proves its fenced
    provider now. The same process must hold the conversation, alone, before the last reads and right before the close."""
    import om_orca_status_prune as saved
    from om_admin_fam_pod import is_processless_disconnected_terminal

    def changed(why):
        return _rebind_hold('pane_changed', 'The old tab is not proved asleep and alone: ' + why)

    def revision(listing):
        return (listing.get('topologyRevisions') or {}).get(pane['worktreeId'])

    def still_asleep():
        listing, _ = _recovery_listing(adapter, runtime, only=pane['handle'])
        same_tab = [row for row in listing['terminals'] if row.get('tabId') == pane['tabId']]
        if (len(same_tab) != 1 or not is_processless_disconnected_terminal(same_tab[0])
                or same_tab[0].get('verdict') != 'exited' or revision(listing) != matched
                or any((same_tab[0].get(k) or None) != (pane.get(k) or None) for k in _REBIND_PANE_KEYS)):
            raise changed('the last list differs.')

    matched = None

    def look(*, saved_too):
        """How the tab ended or woke since it was listed, or None while it is still that sleeping tab."""
        nonlocal matched
        listing, _ = _recovery_listing(adapter, runtime, only=pane['handle'])
        rows, matched = listing['terminals'], revision(listing)
        listed = next((row for row in rows if row['handle'] == pane['handle']), None)
        problem = ''
        if saved_too and listed is not None:
            try:
                problem = saved.saved_single_pane(saved.owner_saved_panes(), listing, listed)
            except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
                problem = f'the saved panes could not be read ({type(error).__name__})'
        fresh = live_terminal(adapter, pane['handle'], runtime)
        if fresh is None and listed is None:
            return 'gone'
        if fresh is None or listed is None:
            raise changed('list and show do not agree that it exists.')
        if not pane.get('tabId') or sum(row.get('tabId') == pane['tabId'] for row in rows) != 1:
            raise changed('its tab is split.')
        if fresh.get('executionHostId') != 'local' or fresh.get('workerId') or fresh.get('taskId'):
            raise changed('it is not a local seat tab.')
        if (allow_woken and is_processless_disconnected_terminal(pane) and fresh.get('connected') is True
                and all(fresh.get(k) == pane.get(k) for k in ('handle', 'tabId', 'leafId', 'worktreeId', 'worktreePath'))):
            if woken_out is not None:
                woken_out.append(fresh)
            return 'woken'
        shown = dict(fresh, ptyId=fresh.get('ptyId') or None, incarnationId=fresh.get('incarnationId') or None,
                     verdict='exited' if fresh.get('verdict') in ('disconnected', 'unverifiable') else fresh.get('verdict'))
        if not all(is_processless_disconnected_terminal(row) for row in (pane, listed, shown)):
            raise changed('it is starting or running.')
        if any((row.get(k) or None) != (pane.get(k) or None) for row in (listed, fresh) for k in _REBIND_PANE_KEYS):
            raise changed('list and show do not name the same pane.')
        if live_seat and not any(row['handle'] == live_seat[0] and row['connected'] is True for row in rows):
            raise changed('the live pane of its seat is not connected.')
        if problem:
            raise RoleProblem('waiting', 'tab_saved_panes_unverified', f'{pane["handle"]} stays open: {problem}.')
        return None

    if ended := look(saved_too=False):
        return ended
    effect_check()
    holder = live_seat[1]() if live_seat else None
    prove_tab_unused(pane, session, worktree=pane.get('worktreePath'), holder=holder, proc=proc)
    if ended := look(saved_too=True):
        return ended
    if live_seat and live_seat[1]() != holder:
        raise changed('the live provider of its seat changed.')
    still_asleep()
    _local_role_call(writes_checked(adapter, effect_check), 'terminal', 'close', '--terminal', pane['handle'], write=True)
    listing, _ = _recovery_listing(adapter, runtime, only=pane['handle'])
    if any(row['handle'] == pane['handle'] for row in listing['terminals']):
        raise _rebind_hold('close_unverified', 'Orca still lists the dead terminal.')
    if closed:
        closed(pane['handle'])
    try:
        prove_tab_unused(pane, session, worktree=pane.get('worktreePath'), holder=holder, proc=proc)
    except RoleProblem as problem:
        if live_seat and problem.code == 'tab_process_alive':
            raise RoleProblem('held', 'conversation_runs_twice',
                              'The seat is live, but look at a second process: ' + problem.message) from problem
        raise
    return 'closed'


def require_exit_session(adapter, runtime, pane, argv, process, record, route):
    """A conversation id in Orca is not a provider session. Read the current provider itself."""
    from om_orca_restart import _current_claude_session, _session

    expected = record['provider_session']
    requested = _session(route['agent'], argv)
    if route['agent'] == 'claude':
        current = _current_claude_session(process, pane['worktreePath'])
    else:
        frame = _rebind_read(adapter, 'terminal', 'read', '--terminal', pane['handle'], '--screen', '--limit', '2000',
                             runtime=runtime)[0].get('terminal')
        screen = frame['tail'][-100:] if complete_display_screen(frame, pane['handle']) else []
        shown, current = codex_footer(screen)
        if 'resume' in argv[1:] and not requested:
            raise _rebind_hold('session_mismatch', 'The Codex resume command is ambiguous.')
        # Orca's bare restore has no UUID footer. Require the exact resume argument, retained rollout
        # and displayed route together. An OS launch with a configured footer must still show its UUID.
        if (not current and requested and requested == expected
                and not any('tui.status_line=' in arg for arg in argv)
                and _retained_session_file(expected, {'worktree': pane['worktreePath']}, route)):
            shown, current = codex_display(screen)
            current = current or requested
        if shown is None and requested and requested == expected:
            raise _rebind_hold('route_unavailable', 'The Codex footer is not available.')
        if shown != route:
            raise _rebind_hold('route_mismatch', 'The Codex footer does not prove the retained route.')
    if current is None and requested and requested == expected:
        raise _rebind_hold('session_unavailable', 'The provider has not confirmed its requested conversation.')
    if not expected or current != expected or requested not in (None, expected):
        raise _rebind_hold('session_mismatch', 'The active provider does not prove the retained conversation.')


def _rebind_inventory(adapter, runtime=None):
    from om_admin_fam_pod import inventory_handles, is_processless_disconnected_terminal

    result, runtime = _rebind_read(adapter, 'terminal', 'list', '--limit', '1000', runtime=runtime)
    try:
        handles = inventory_handles(result)
        rows = result['terminals']
        if len(handles) != len(rows) or any(not HANDLE.fullmatch(row['handle']) for row in rows):
            raise ValueError('terminal inventory')
        active = [row for row in rows if not is_processless_disconnected_terminal(row)]
        if any(not isinstance(row.get('worktreePath'), str) or not row['worktreePath']
               or not isinstance(row.get('executionHostId'), str) or not row['executionHostId']
               or type(row.get('connected')) is not bool for row in active):
            raise ValueError('terminal inventory')
    except ValueError:
        raise _rebind_hold('inventory_unavailable', 'Orca did not provide a complete terminal inventory.') from None
    return {row['handle']: row for row in active}, runtime


_REBIND_PANE_KEYS = ('handle', 'incarnationId', 'ptyId', 'tabId', 'leafId', 'worktreePath', 'worktreeId',
                     'executionHostId', 'agentIdentity')


def _rebind_pane(rows, record):
    worktree = record['worktree']
    live = [pane for pane in rows.values() if pane['connected'] and pane['worktreePath'] == worktree]
    if not live:
        raise _rebind_hold('no_candidate', 'No connected Orca pane is in the exact reserved role worktree.')
    if len(live) != 1:
        raise _rebind_hold('ambiguous', 'More than one connected Orca pane is in the reserved role worktree.')
    pane = live[0]
    if (pane['executionHostId'] != 'local' or pane.get('orphaned') is not False
            or not all(isinstance(pane.get(key), str) and pane[key] for key in _REBIND_PANE_KEYS)
            or len(pane['incarnationId']) > 200
            or pane['incarnationId'] == record['incarnation']
            or pane.get('paneKey') not in (None, pane['tabId'] + ':' + pane['leafId'])):
        raise _rebind_hold('pane_unverified', 'Orca did not prove the replacement pane and its local incarnation.')
    return {key: pane[key] for key in _REBIND_PANE_KEYS}


def _rebind_endpoint(adapter, runtime, pane, branch, *, pane_key=None):
    workspace, _ = _rebind_read(adapter, 'worktree', 'show', '--worktree', 'path:' + pane['worktreePath'],
                                runtime=runtime)
    worktree = workspace.get('worktree')
    if (not isinstance(worktree, dict) or worktree.get('path') != pane['worktreePath']
            or worktree.get('id') != pane['worktreeId'] or worktree.get('hostId') != 'local'
            or worktree.get('isMainWorktree') is not False
            or worktree.get('branch') not in (branch, 'refs/heads/' + branch)
            or not isinstance(worktree.get('instanceId'), str) or not worktree['instanceId']):
        raise _rebind_hold('worktree_unverified', 'Orca did not prove the reserved local role worktree and branch.')
    result, _ = _rebind_read(adapter, 'terminal', 'show', '--terminal', pane['handle'], runtime=runtime)
    shown = result.get('terminal')
    if (not isinstance(shown, dict) or shown.get('connected') is not True or shown.get('orphaned') is not False
            or any(shown.get(key) != value for key, value in pane.items())
            or (pane_key is not None and shown.get('paneKey') not in (None, pane_key))):
        raise _rebind_hold('pane_unverified', 'The exact replacement pane did not survive native readback.')
    return worktree['instanceId']


def _rebind_live_process(pid, *, proc=pathlib.Path('/proc')):
    try:
        return process_stat(pid, proc=proc)
    except (FileNotFoundError, ProcessLookupError):
        return None
    except RecordError as error:
        if str(error) == 'Process exited':
            return None
        raise


def _reopened_provider(pane, *, role, allow_missing_scope=False, allow_unfenced=False, proc=pathlib.Path('/proc')):
    """Find one live owner provider, pinned to Orca ancestry, foreground TTY, cwd and inherited pane keys."""
    from om_admin_fam_pod import LauncherScan
    from om_coordinator_launch import Refused, analyst_pane_matches, codex_runtime_paths, process_arguments
    from om_orca_restart import MAX_ENV, _bounded_words

    budget = LauncherScan()
    read = budget.call
    agent = pane['agentIdentity']
    if agent not in ('claude', 'codex'):
        raise _rebind_hold('launch_unverified', f'A standing role cannot run on the provider {agent!r}.')
    try:
        service = read(orca_service_group_before, budget.deadline)
        if not service:
            raise RecordError('Orca service is unavailable.')
        _, control_group = service
        uid = c.uidgid()[0]
        if agent == 'codex':
            _, binary = read(codex_runtime_paths, agent_executable('codex'))
            expected = read(binary.stat)

        def inspect(path, row):
            if (row['uid'] != uid or row['group'] != row['foreground'] or row['group'] <= 0 or not row['tty']
                    or read(os.readlink, path / 'cwd') != pane['worktreePath']
                    or not read(analyst_pane_matches, path, pane, unique=True)
                    or not read(in_orca_service, row['pid'], control_group, proc=proc)):
                return None
            if role == 'analyst' and read((path / 'stat').read_text).rpartition(')')[2].split()[:1] == ['T']:
                return None  # A stopped twin is checked separately, never the active foreground seat.
            if agent == 'claude':
                try:
                    pinned = read(provider_process, row['pid'], proc=proc)
                except RecordError as error:
                    if str(error) == 'The native provider executable is not an installed Claude version.':
                        return None
                    raise
                if pinned != {'pid': row['pid'], 'start_ticks': row['start_ticks']}:
                    raise RecordError('Claude process changed.')
            else:
                actual = read((path / 'exe').stat)
                if (actual.st_dev, actual.st_ino) != (expected.st_dev, expected.st_ino):
                    return None
            return read(process_arguments, path)

        matches = []
        for path in proc.iterdir():
            budget.entry()
            if not path.name.isdecimal() or int(path.name) <= 1:
                continue
            pid = int(path.name)
            try:
                row = read(process_stat, pid, proc=proc, include_session=True)
                if row['uid'] != uid or is_phone_container_process(path, row, budget=budget):
                    continue
                arguments = inspect(path, row)
            except (FileNotFoundError, ProcessLookupError, Refused):
                if read(_rebind_live_process, pid, proc=proc) is None:
                    continue
                raise
            except RecordError as error:
                if str(error) == 'Process exited':
                    continue
                raise
            if arguments is not None:
                matches.append((row, arguments))
        if agent == 'claude':       # Claude's own background service is no second provider, unless it has this conversation.
            idle = [match for match in matches if _idle_claude_service(
                proc / str(match[0]['pid']), match[0], None, proc=proc, budget=budget)]
            own = [match for match in matches if match not in idle]
            named = {word for _, words in own for word in words if SESSION.fullmatch(word)}
            matches = own + [match for match in idle if named.intersection(match[1])]
        if len(matches) != 1:
            raise _rebind_hold('process_unverified', 'The exact pane has no unique provable running provider. ' + (
                'Found: ' + ', '.join(str(row['pid']) for row, _ in matches[:8]) if matches else 'Found none.'))
        row, arguments = matches[0]
        pid = row['pid']
        environ = read(_bounded_words, proc / str(pid) / 'environ', MAX_ENV)
        scope = [word for word in environ if word.startswith('OM_BROWSER_SCOPE=')]
        owner = [word for word in environ if word.startswith('OM_OWNER_SESSION=')]
        required_scope = role_browser_env(role)['OM_BROWSER_SCOPE']
        scope_optional = allow_unfenced or (
            allow_missing_scope and role == 'lead' and required_scope == 'none'
            and not ROLE_BROWSER_POLICY[role]['servers']
        )
        scope_verified = scope == ['OM_BROWSER_SCOPE=' + required_scope] or (scope_optional and not scope)
        if role == 'analyst' and any(word.startswith('OM_BROWSER_ROLE=') and word != 'OM_BROWSER_ROLE=Analyst'
                                     for word in environ):
            raise _rebind_hold('launch_unverified', 'The foreground provider belongs to a different role.')
        if (not scope_verified
                or len(owner) > 1 or owner == ['OM_OWNER_SESSION=1']):
            raise _rebind_hold('launch_unverified', 'The provider does not prove the standing role browser scope.')
        if (read(process_stat, pid, proc=proc, include_session=True) != row
                or inspect(proc / str(pid), row) != arguments
                or read(orca_service_group_before, budget.deadline) != service):
            raise RecordError('The native provider or Orca process changed.')
        return {'pid': pid, 'start_ticks': row['start_ticks']}, arguments
    except (OSError, ValueError, Refused, subprocess.TimeoutExpired):
        raise _rebind_hold('process_unverified', 'The native provider process evidence is unavailable or changed.') from None


def _rebind_invocation(role, agent, argv, *, worktree=None):
    """Consume only known option forms for fenced standing-role launches."""
    if role in ('lead', 'coordinator') and agent == 'codex':
        argv = without_codex_folder_args(argv, worktree)
    variants = _accepted_role_mcp_flags(role, agent)
    if agent == 'claude':
        boolean_flags = {'--strict-mcp-config', '--dangerously-skip-permissions'}
        value_flags = {'--model', '--effort', '--name', '--resume', '-r', '--session-id', '--settings',
                       '--autocompact', '--mcp-config', '--disallowed-tools'}
    else:
        boolean_flags = {'--no-daemon', '--no-alt-screen', '--dangerously-bypass-approvals-and-sandbox'}
        value_flags = {'--config', '-c', '--model', '-m'}

    options, configs, sessions = {}, [], []
    words = iter(argv[1:])
    invalid = 'The live provider invocation does not prove an exact interactive session.'
    for word in words:
        if agent == 'codex' and word == 'resume':
            sessions.append(next(words, ''))
            continue
        name, equals, value = word.partition('=')
        if name in boolean_flags and not equals and name not in options:
            options[name] = None
            continue
        repeatable = agent == 'codex' and name in ('--config', '-c')
        if name not in value_flags or (not repeatable and name in options):
            raise _rebind_hold('session_unavailable', invalid)
        value = value if equals else next(words, '')
        if not value or value.startswith('-'):
            raise _rebind_hold('session_unavailable', invalid)
        if agent == 'codex' and name in ('--config', '-c'):
            configs.append(value)
        else:
            options[name] = value

    if agent == 'claude':
        sessions = [options[name] for name in ('--resume', '-r', '--session-id') if name in options]
    if len(sessions) != 1 or not SESSION.fullmatch(sessions[0]):
        raise _rebind_hold('session_unavailable', invalid)
    session = sessions[0]

    if agent == 'claude':
        fenced = ('--strict-mcp-config' in options and '--settings' in options
                  and any(all(options.get(name) == value for name, value in zip(fences[1::2], fences[2::2]))
                          for fences in variants))
    else:
        keys = [value.partition('=')[0] for value in configs]
        unique_kv = len(set(keys)) == len(keys) and all('=' in value for value in configs)
        fenced = unique_kv and any(
            set(expected) <= set(configs)
            and set(keys) <= {'model', 'model_reasoning_effort', 'tui.status_line',
                              *(value.partition('=')[0] for value in expected)}
            for expected in (fences[1::2] for fences in variants)
        )
    if not fenced:
        raise _rebind_hold('launch_unverified', 'The provider does not prove the standing role MCP launch flags.')
    return session, options


def _director_launch_options(argv):
    """Every value a live Claude argv gives each Director launch option, including Claude's equals syntax.

    Unrelated switches are skipped, so they cannot hide a missing setting."""
    found = {name: [] for name in ('--strict-mcp-config', '--mcp-config', '--disallowed-tools', '--settings',
                                   '--autocompact')}
    words = iter(argv[1:])
    for word in words:
        if word == '--':
            break
        name, equals, value = word.partition('=')
        if name in found:
            found[name].append(value if equals else None if name == '--strict-mcp-config' else next(words, ''))
    return found


def _director_watch_gaps(options, window):
    """The launch settings the Watch contract names: the state-card hooks and the compaction window."""
    from om_director_card import hook_settings

    settings = options['--settings']
    try:
        hooks = json.loads(settings[0]).get('hooks') if len(settings) == 1 else None
    except (ValueError, AttributeError, RecursionError):
        hooks = None
    missing = []
    if not isinstance(hooks, dict) or any(hooks.get(event) != spec for event, spec in hook_settings().items()):
        missing.append('--settings with the Director state-card hooks')
    if options['--autocompact'] != [window]:
        missing.append(f'--autocompact {window}')
    return missing


def director_catalog_gaps(record, argv):
    """What the live Director launch lacks of its exact role catalog. An empty list is the full catalog.

    Refuse unexpected MCP settings."""
    if not isinstance(argv, list) or not argv:
        return ['readable launch arguments']
    route = admitted_route(record)
    if route['agent'] == 'codex':
        configs = [value for flag, value in zip(argv[1:], argv[2:]) if flag in ('--config', '-c')]
        configs += [word.partition('=')[2] for word in argv[1:] if word.startswith('--config=')]
        return [wanted for wanted in role_mcp_flags('director', 'codex')[1::2]
                if [value for value in configs if value.partition('=')[0] == wanted.partition('=')[0]] != [wanted]]
    options = _director_launch_options(argv)
    strict, _, servers, _, denied = role_mcp_flags('director', 'claude')
    gaps = [] if options[strict] == [None] else [strict]
    if options['--mcp-config'] != [servers]:
        gaps.append('--mcp-config with an empty server list')
    if options['--disallowed-tools'] != [denied]:
        gaps.append('--disallowed-tools that blocks the browser')
    return gaps + _director_watch_gaps(options, claude_autocompact_window('director', record.get('project'), route))


def director_launch_observation(records, adapter):
    """Read the local Director's launch contract even in a restored, unfenced pane."""
    director = records.get('director', strict=True)
    place = placement('director')
    boot = st.boot_id()
    if (not director or director.get('state') != 'running' or director.get('pending')
            or director.get('retire_close') or director.get('host') != 'local'
            or director.get('worktree') != place['worktree'] or director.get('branch') != place['branch']
            or director.get('boot_id') != boot or not RUN.fullmatch(str(director.get('run')))):
        return None
    route = _route(director.get('effective_route'))
    window = claude_autocompact_window('director', place['project'], route)
    if window is None:
        return None

    rows, runtime = _rebind_inventory(adapter)
    live = [row for row in rows.values() if row['connected'] and row['worktreePath'] == place['worktree']]
    if len(live) != 1:
        return None
    pane = live[0]
    if (not _exact_role_pane(pane, director) and director['terminal'] in rows
            or pane['executionHostId'] != 'local' or pane.get('orphaned') is not False
            or pane.get('agentIdentity') not in (None, '', 'claude')
            or not all(isinstance(pane.get(key), str) and pane[key]
                       for key in _REBIND_PANE_KEYS if key != 'agentIdentity')):
        return None
    pane = {key: pane.get(key) for key in _REBIND_PANE_KEYS}
    _rebind_endpoint(adapter, runtime, pane, place['branch'])
    process, argv = _reopened_provider(dict(pane, agentIdentity='claude'), role='director', allow_unfenced=True)
    if records.get('director', strict=True) != director or st.boot_id() != boot:
        return None
    return {'process': (boot, process['pid'], process['start_ticks']),
            'run': director['run'], 'missing': _director_watch_gaps(_director_launch_options(argv), window)}


def _rebind_claude_status(record, settings, process, *, allow_missing_settings=False):
    """Use a fresh status sample only when this invocation carries the retained callback (or unfenced restore)."""
    nonce = record.get('status_nonce')
    if (not settings and not allow_missing_settings) or not isinstance(nonce, str) or not NONCE_RE.fullmatch(nonce):
        return None
    try:
        if settings and not statusline_matches(json.loads(settings).get('statusLine'),
                                               statusline_settings(record)['statusLine']):
            return None
        sample = read_status_file(status_path(record['project'], nonce, status_task(record)))
        now = time.time()
        started = now - time.clock_gettime(time.CLOCK_BOOTTIME) + int(process['start_ticks']) / os.sysconf('SC_CLK_TCK')
        observed = _stamp(sample['observed_at'])
        if sample.get('schema') == 1 and observed is not None and max(started, now - FRESH_SECONDS) <= observed <= now:
            return sample
    except (OSError, ValueError, AttributeError, KeyError, TypeError, RecursionError, st.StoreError):
        pass
    return None


def _legacy_claude_status_nonce(record, argv):
    """Recover the nonce from the exact OS callback when an old launch receipt omitted it."""
    _, options = _rebind_invocation(record['role'], 'claude', argv)
    try:
        line = json.loads(options['--settings'])['statusLine']
        command = line['command']
        if not isinstance(command, str):
            raise TypeError('Status callback command must be a string.')
        words = shlex.split(command)
        placeholder = '0' * 32
        expected = statusline_settings(dict(record, status_nonce=placeholder))['statusLine']
        slot = shlex.split(expected['command']).index(placeholder, 5)
        nonce = words[slot]
        if NONCE_RE.fullmatch(nonce) and statusline_matches(
                line, statusline_settings(dict(record, status_nonce=nonce))['statusLine']):
            return nonce
    except (KeyError, IndexError, TypeError, ValueError, RecursionError, RecordError):
        pass
    raise _rebind_hold('launch_unverified', 'The legacy provider does not prove its OS status callback.')


def _rebind_provider_route(adapter, runtime, pane, argv, process, record, route, *, resumed=False, allow_unfenced=False):
    agent = route['agent']
    session = record['provider_session']
    if allow_unfenced:
        observed_inv = None
        # If the restored process still carries explicit standing-role fence flags, verify them strictly
        # (e.g. a lead must never adopt a pane carrying Director MCP configs).
        fence_flags = ({'--strict-mcp-config', '--mcp-config', '--disallowed-tools', '--settings'}
                       if agent == 'claude' else set())
        if any(word.partition('=')[0] in fence_flags for word in argv[1:]):
            observed_inv, _ = _rebind_invocation(record['role'], agent, argv)
        elif agent == 'codex':
            words_iter = iter(argv[1:])
            cfg_keys = set()
            for word in words_iter:
                name, eq, val = word.partition('=')
                if name in ('--config', '-c'):
                    val = val if eq else next(words_iter, '')
                    if '=' in val:
                        cfg_keys.add(val.partition('=')[0])
            if not cfg_keys <= {'model', 'model_reasoning_effort', 'tui.status_line'}:
                observed_inv, _ = _rebind_invocation(record['role'], agent, argv, worktree=pane.get('worktreePath'))
        if observed_inv is not None and observed_inv != session:
            raise _rebind_hold('session_mismatch', 'The live provider session differs from the retained role session.')

        def _read(*words):
            result, _ = _rebind_read(adapter, *words, runtime=runtime)
            return {'ok': True, 'result': result}

        expected_orca_id = record.get('orca_session_id')
        try:
            identity = orca_pane_identity(
                _read, pane,
                expected_session=expected_orca_id,
                expected_agent=agent,
                expected_worktree=pane['worktreePath'],
            )
        except RecordError as exc:
            if exc.reason == 'foreign_uuid':
                raise _rebind_hold('session_mismatch', 'The live provider session differs from the retained role session.') from None
            if exc.reason in ('duplicate_session', 'ambiguous'):
                raise _rebind_hold('ambiguous', str(exc)) from None
            raise _rebind_hold('session_unavailable', str(exc)) from None

        proved_retained = bool(expected_orca_id) or (observed_inv == session)
        # Check any explicit session flag in argv without rejecting unrelated wrapper/provider flags.
        argv_sessions = []
        words_iter = iter(argv[1:])
        for word in words_iter:
            if agent == 'codex' and word == 'resume':
                val = next(words_iter, '')
                if val and SESSION.fullmatch(val):
                    argv_sessions.append(val)
                continue
            name, eq, val = word.partition('=')
            if agent == 'claude' and name in ('--resume', '-r', '--session-id'):
                val = val if eq else next(words_iter, '')
                if val and SESSION.fullmatch(val):
                    argv_sessions.append(val)
        if argv_sessions:
            if any(item != session for item in argv_sessions):
                raise _rebind_hold('session_mismatch', 'The live provider session differs from the retained role session.')
            proved_retained = True

        if agent == 'claude':
            sample = _rebind_claude_status(record, None, process, allow_missing_settings=True)
            if sample is not None:
                if sample.get('session_id') != session:
                    raise _rebind_hold('session_mismatch', 'The live Claude status differs from the retained role session.')
                if any(sample.get(key) not in (None, '', route[key]) for key in ('model', 'effort')):
                    raise _rebind_hold('route_mismatch', 'The live Claude status differs from the retained role route.')
                proved_retained = True
        else:
            frame, _ = _rebind_read(adapter, 'terminal', 'read', '--terminal', pane['handle'], '--screen', '--limit', '2000',
                                    runtime=runtime)
            screen = frame.get('terminal')
            observed_route, footer_session = (codex_footer(screen['tail'][-100:])
                                              if complete_display_screen(screen, pane['handle']) else (None, None))
            if footer_session:
                if footer_session != session:
                    raise _rebind_hold('session_mismatch', 'The live Codex footer differs from the retained role session.')
                proved_retained = True
            if observed_route is not None and observed_route != route:
                raise _rebind_hold('route_mismatch', 'The live provider route differs from the retained role route.')
        if not proved_retained:
            raise _rebind_hold('session_unavailable',
                               'The live pane does not positively prove the retained role session.')
        return identity['session']

    observed, options = _rebind_invocation(record['role'], agent, argv, worktree=pane.get('worktreePath'))
    sample = None
    if agent == 'claude':
        sample = _rebind_claude_status(record, options.get('--settings'), process)
    if observed != session:
        raise _rebind_hold('session_mismatch', 'The live provider session differs from the retained role session.')
    if agent == 'claude':
        if resumed and not {'--resume', '-r'} & options.keys():
            raise _rebind_hold('session_unavailable', 'The live Claude invocation does not resume the retained session.')
        model, effort = options.get('--model'), options.get('--effort')
        if resumed and sample is None:
            raise _rebind_hold('session_unavailable', 'Claude has not reported the retained session from this process.')
        if sample is not None:
            if sample.get('session_id') != session:
                raise _rebind_hold('session_mismatch', 'The live Claude status differs from the retained role session.')
            if any(sample.get(key) not in (None, '', route[key]) for key in ('model', 'effort')):
                raise _rebind_hold('route_mismatch', 'The live Claude status differs from the retained role route.')
            model, effort = model or sample.get('model'), effort or sample.get('effort')
        observed_route = {'agent': agent, 'model': model, 'effort': effort} if model and effort else None
    else:
        frame, _ = _rebind_read(adapter, 'terminal', 'read', '--terminal', pane['handle'], '--screen', '--limit', '2000',
                                runtime=runtime)
        screen = frame.get('terminal')
        observed_route, footer_session = (codex_footer(screen['tail'][-100:])
                                          if complete_display_screen(screen, pane['handle']) else (None, None))
        if footer_session and footer_session != session:
            raise _rebind_hold('session_mismatch', 'The live Codex footer differs from the retained role session.')
    if observed_route is None:
        raise _rebind_hold('route_unavailable', 'The live provider does not prove the exact model and effort.')
    if observed_route != route:
        raise _rebind_hold('route_mismatch', 'The live provider route differs from the retained role route.')


def _rebind_run(adapter, runtime, record, pane, *, confirmed=False, allow_retained_current=False):
    run_id, old, handle = record['run'], record['terminal'], pane['handle']
    shown, _ = _rebind_read(adapter, 'orchestration', 'run-show', '--id', run_id, runtime=runtime)
    current, _ = _rebind_read(adapter, 'orchestration', 'run-current', '--from', handle, runtime=runtime)
    run = shown.get('run')
    binding = _role_run_binding(run, run_id)
    if binding is None or 'run' not in current:
        raise _rebind_hold('run_unverified', 'Orca did not prove the retained Run and current pane binding.')
    current = current['run']
    holder, generation = binding
    pane_key = pane['tabId'] + ':' + pane['leafId']
    stale_retained = (allow_retained_current and not confirmed and runtime != record.get('orca_runtime')
                      and holder in (None, old) and holder != handle)
    current_pane_key = run.get('coordinator_pane_key') if stale_retained else pane_key
    if (holder not in (None, old, handle)
            or (holder == handle and run.get('coordinator_pane_key') not in (None, pane_key))
            or (current is not None and not _run_matches(current, run_id, binding, current_pane_key))
            or (stale_retained and current is not None
                and current.get('coordinator_pane_key') not in (None, current_pane_key))):
        raise _rebind_hold('run_conflict', 'The retained Run or the replacement pane has a different native binding.')
    if (runtime != record.get('orca_runtime') and type(record.get('run_generation')) is int
            and generation < record['run_generation']):
        raise _rebind_hold('run_conflict', 'The retained Run has an older generation than recorded.')
    bound = holder == handle and current is not None
    if confirmed and not bound:
        holder_state = 'unbound' if holder is None else 'replacement pane' if holder == handle else 'previous pane'
        current_state = 'no Run' if current is None else 'matching Run'
        raise _rebind_hold(
            'run_unverified', 'Orca did not read back the replacement as the retained Run coordinator.',
            detail=f'Run holder: {holder_state}. Replacement pane: {current_state}. Run generation: {generation}.',
        )
    # Native run-use detaches any other Runs bound to this pane, and run-current exposes only the newest.
    if current is not None and not bound and not stale_retained:
        raise _rebind_hold('run_conflict', 'The pane already has a Run binding that Orca has not proved safe to replace.')
    return generation if confirmed else bound


def _rebind_prior_exited(record):
    from om_coordinator_launch import _identity

    process = record.get('provider_process')
    if not _identity(process):
        return False  # A stale Orca handle alone cannot certify the old provider's exit.
    try:
        current = _rebind_live_process(process['pid'])
        if current is None or current['start_ticks'] != process['start_ticks']:
            return True
    except (OSError, ValueError):
        pass
    raise _rebind_hold('old_process_unverified', 'The retained provider process may still be running.')


def _settle_abandoned_pending(records, adapter, record, place, *, effect_check=None, expected_runtime=None,
                              proc=pathlib.Path('/proc')):
    """Settle a pending role_launch whose recorded Orca runtime is gone and pane is absent.

    On the same runtime only a first launch is settled, and only one that provably has no Run."""
    from om_admin_fam_pod import _reply_runtime

    if not record or record.get('retire_close') is not None:
        return record, None
    pending = record.get('pending')
    if not isinstance(pending, dict) or pending.get('kind') != 'role_launch':
        return record, None
    first_launch = pending.get('first_launch') is True
    dispatch_runtime = pending.get('dispatch_runtime') if first_launch else None
    pending_runtime = pending.get('runtime') or dispatch_runtime
    pending_boot = pending.get('boot_id')
    current_boot = st.boot_id() if first_launch else None
    if (not isinstance(pending_runtime, str) or not c.ORCA_RUNTIME_ID.fullmatch(pending_runtime)
            or not isinstance(record.get('runtime_history', []), list)):
        return record, None
    if first_launch and not UUID_RE.fullmatch(str(pending_boot)):
        return record, None
    if (first_launch and pending_boot == current_boot and not pending.get('runtime')
            and not _create_settled(record.get('updated_at'))):
        raise _first_launch_hold(CREATE_MAY_LAND)  # No proof that the dispatch returned on this boot.
    rows, live_runtime = _rebind_inventory(adapter, expected_runtime)
    same_runtime = live_runtime in (pending_runtime, dispatch_runtime)
    unsent_run = same_runtime and first_launch and pending.get('run_dispatched') is not True
    if unsent_run:
        _prove_first_launch_gone(adapter, record, place, live_runtime, proc=proc)
    ended_run = False
    if first_launch and pending.get('run_dispatched') is True and pending.get('run_refused') is not True:
        record = _resolve_first_launch_request(records, adapter, record, live_runtime, effect_check=effect_check)
        pending = record['pending']
        if pending.get('run_refused') is not True:
            receipt = pending.get('run_receipt')
            if not isinstance(receipt, dict):
                return record, None  # A pane's current Run alone does not identify the original request.
            recovered = _recover_first_launch(records, adapter, record, place, rows, live_runtime,
                                              effect_check=effect_check, proc=proc)
            if recovered is not None:
                return recovered['record'], recovered
            ended_run = _first_launch_run_ended(adapter, receipt, live_runtime)
            if not ended_run:
                return record, None
    if same_runtime and not (first_launch and (unsent_run or ended_run or pending.get('run_refused') is True)):
        return record, None
    pane_receipt = pending.get('pane')
    pending_handle = pane_receipt['terminal'] if unsent_run and pane_receipt is not None else None
    if pane_receipt is not None and not unsent_run:
        if not isinstance(pane_receipt, dict):
            return record, None
        pending_handle = pane_receipt.get('terminal')
        if not isinstance(pending_handle, str) or not HANDLE.fullmatch(pending_handle):
            return record, None
        if pending_handle in rows:
            return record, None
        shown = _local_role_call(adapter, 'terminal', 'show', '--terminal', pending_handle)
        # Only the Orca start that opened the pane can say that it was closed. After another start it is stale.
        facts = (dict(incarnation=pane_receipt.get('incarnation'), pane_key=pane_receipt.get('pane_key'),
                      session=pending.get('provider_session'), worktree=place['worktree'])
                 if pane_receipt.get('orca_runtime') == live_runtime else {})
        if not tab_closed(shown, live_runtime, pending_handle, codes=('terminal_handle_stale',), proc=proc, **facts):
            return record, None

    if first_launch and not unsent_run:
        # A new Orca runtime can reattach the same provider under a different handle.
        if pane_receipt is not None and (pane_receipt.get('worktree') != place['worktree']
                                         or pane_receipt.get('orca_runtime') != pending_runtime):
            return record, None
        panes, tabs = _role_tabs(adapter, live_runtime, place['worktree'])
        session = pending.get('provider_session')
        binding = dict(place, host='local', terminal=pending_handle, incarnation=(pane_receipt or {}).get('incarnation'),
                       boot_id=current_boot, effective_route=pending.get('route'),
                       provider_session=session, requested_provider_session=session)
        if panes or tabs or not _prove_session_absent(binding, proc=proc, require_pane=pane_receipt is not None,
                                                      launch_nonce=pending.get('attempt')):
            return record, None
        panes, tabs = _role_tabs(adapter, live_runtime, place['worktree'])
        if panes or tabs:
            return record, None

    nonce = pending.get('attempt')
    if (pending.get('action') in ('resume', 'bring-back', 'restart') and pending.get('run') == record.get('run')
            and pending.get('previous') == runtime_binding(record) and NONCE_RE.fullmatch(str(nonce))):
        route = pending.get('route', record.get('effective_route'))
        session = pending.get('provider_session', record.get('provider_session'))
        attempt_boot = pending.get('boot_id', record.get('boot_id'))
        candidate = dict(record, state='running', pending=None, status_nonce=nonce,
                         requested_route=route, effective_route=route, provider_session=session,
                         requested_provider_session=session, boot_id=attempt_boot,
                         session_reuse={'mode': 'resumed', 'session': session})
        if attempt_boot == st.boot_id():
            if not settled_standing_role(candidate):
                raise _rebind_hold('pending_unverified', 'The active boot has an unproved role launch attempt.')
            try:
                process = _reconcile_process_observation(candidate, proc=proc)
            except RoleProblem as error:
                # A proved original provider may have survived instead of the attempted launch.
                original = dict(record, state='running', pending=None)
                if (error.code != 'rebind_launch_unverified'
                        or not settled_standing_role(original)
                        or _reconcile_process_observation(original, proc=proc) is None):
                    raise
                process = None
            if process is not None:
                adopted = _reconcile_fenced_role(records, adapter, candidate, effect_check=effect_check, proc=proc,
                                                  observed=process, attempt_record=record)
                if not adopted['ok']:
                    raise RoleProblem(adopted['outcome'], adopted['code'], adopted['message'])
                return adopted['record'], adopted

    role, project = place['role'], place['project']

    def abandon(row):
        if row != record:
            raise _rebind_hold('record_changed', 'The role record changed during pending settlement.')
        row['pending'] = None
        if row.get('state') == 'starting':
            row['state'] = 'parked'
        history = row.setdefault('runtime_history', [])
        entry = {
            'kind': 'pending_abandoned',
            'reason': ('unsent_run_pane_absent' if unsent_run else 'ended_run_pane_absent' if ended_run
                       else 'refused_run_pane_absent') if same_runtime else 'orca_runtime_gone',
            'observed_at': time.time(),
            'pending_action': pending.get('action'),
            'pending_runtime': pending_runtime,
            'live_runtime': live_runtime,
        }
        if pending_handle is not None:
            entry['pending_terminal'] = pending_handle
        if isinstance(pending.get('attempt'), str):
            entry['pending_attempt'] = pending['attempt']
        if first_launch:
            entry['pending_boot_id'] = pending_boot
            entry['pending_dispatch_runtime'] = dispatch_runtime
        if UUID_RE.fullmatch(str(pending.get('run_request'))):
            entry['pending_run_request'] = pending['run_request']
        history.append(entry)
        del history[:-16]

    if effect_check:
        with _RoleLaunch(records, role, project, record, effect_check).guard():
            updated = records.change_locked(role, project, abandon)
    else:
        updated = records.change(role, project, abandon)
    if first_launch:
        return updated, _result('reconcile', role, project, updated, code='first_launch_settled', native_state='absent',
                                message='The earlier first launch has ended. Start the seat again.')
    return updated, None


def _missing_process(record):
    return record.get('provider_process') is None and ('provider_process' in record or 'provider_session' in record)


def _reconcile_reopened(records, adapter, record, place, *, effect_check=None, expected_runtime=None,
                        boot_only: bool = False, director_relaunch: bool = False, proc=pathlib.Path('/proc'),
                        repair_process=True, repair_only=False):
    from om_admin_fam_pod import _reply_runtime
    from om_coordinator_launch import _identity

    role, project = place['role'], place['project']
    if record is None:
        return _result('reconcile', role, project, None, code='no_record', native_state='unstarted')
    if problem := _director_branch_problem(role, place, record):
        return _result('reconcile', role, project, record, outcome='held', code=problem[0], message=problem[1])
    try:
        if record.get('retire_close') is not None:
            raise _rebind_hold('retirement_unverified', 'The prior retirement close is not settled.')
        record, adopted = _settle_abandoned_pending(
            records, adapter, record, place, effect_check=effect_check, expected_runtime=expected_runtime, proc=proc,
        )
        if adopted is not None:
            return adopted
        pending = record.get('pending')
        if isinstance(pending, dict) and pending.get('first_launch') is True:
            return _result('reconcile', role, project, record, outcome='held', code='role_launch_pending',
                           message='The first launch is still pending. Its exact pane and Run need readback.')
        if settled_standing_role(record):
            return _reconcile_fenced_role(records, adapter, record, effect_check=effect_check, proc=proc,
                                          boot_only=boot_only, expected_runtime=expected_runtime,
                                          repair_process=repair_process, repair_only=repair_only)
        old = record.get('terminal')
        if (not isinstance(old, str) or not HANDLE.fullmatch(old)
                or not isinstance(record.get('incarnation'), str) or not 0 < len(record['incarnation']) <= 200):
            raise _rebind_hold('record_unverified', 'The role has no exact recorded terminal and incarnation.')
        rows, runtime = _rebind_inventory(adapter, expected_runtime)
        same_pane = False
        recorded_process = record.get('provider_process')
        if (director_relaunch and role == 'director' and runtime == record.get('orca_runtime')
                and _exact_role_pane(rows.get(old), record) and record.get('boot_id') == st.boot_id()
                and _identity(recorded_process)):
            prior = _rebind_live_process(recorded_process['pid'])
            same_pane = prior is None or prior['start_ticks'] != recorded_process['start_ticks']
        pane = rows.get(old)
        live = (pane and not same_pane and pane['connected'] and pane.get('orphaned') is False
                and pane['executionHostId'] == 'local' and pane.get('incarnationId') == record['incarnation']
                and pane['worktreePath'] == place['worktree'])
        if repair_only and (not live or runtime != record.get('orca_runtime')):
            raise _rebind_hold('pane_unverified', 'The recorded role pane is no longer live.')
        if old in rows and not same_pane:
            if live:
                if record['state'] != 'running' or record.get('pending') is not None:
                    raise _rebind_hold('record_unverified', 'The recorded pane is live but the role is not settled and running.')
                if runtime == record.get('orca_runtime'):
                    run_id, rec_gen = record.get('run'), record.get('run_generation')
                    repair = repair_process and _missing_process(record)
                    observed_gen = None
                    if (isinstance(run_id, str) and RUN.fullmatch(run_id) and type(rec_gen) is int
                            and isinstance(pane.get('tabId'), str) and isinstance(pane.get('leafId'), str)):
                        try:
                            observed_gen = _rebind_run(adapter, runtime, record, pane, confirmed=True)
                        except RoleProblem:
                            if repair:
                                raise
                    if repair:  # Only legacy records lack the inputs for the standing-role observer.
                        route = _route(record.get('effective_route'))
                        if (observed_gen is None or observed_gen != rec_gen or not route or record.get('session_conflict')
                                or record['worktree'] != place['worktree']
                                or record.get('pane_key') not in (None, f"{pane['tabId']}:{pane['leafId']}")):
                            raise _rebind_hold('process_unverified', 'The retained role binding could not be proved.')
                        state, process = _inspect_live_role_pane(adapter, runtime, pane, record, route, proc=proc)
                        if state != 'live_provider':
                            raise _rebind_hold('process_unverified', 'No live provider proves this role.')
                        update = {'provider_process': process}
                    else:
                        update = {'run_generation': observed_gen} if observed_gen is not None and observed_gen > rec_gen else None
                    if update:
                        with _RoleLaunch(records, role, project, record, effect_check).guard():
                            record = records.change_locked(role, project, lambda row: row.update(update))
                    return _result('reconcile', role, project, record, code='reconciled_live', native_state='live')
                if record.get('boot_id') == st.boot_id():
                    live_route = _route(record.get('effective_route'))
                    if live_route is not None:
                        try:
                            pane_state, prov_id = _inspect_live_role_pane(
                                adapter, runtime, pane, record, live_route, proc=proc)
                        except RoleProblem:
                            pane_state, prov_id = None, None
                        if (pane_state == 'live_provider'
                                and (record.get('provider_process') is None or record['provider_process'] == prov_id)):
                            run_id, rec_gen = record.get('run'), record.get('run_generation')
                            observed_gen = None
                            if (isinstance(run_id, str) and RUN.fullmatch(run_id) and type(rec_gen) is int
                                    and isinstance(pane.get('tabId'), str) and isinstance(pane.get('leafId'), str)):
                                try:
                                    observed_gen = _rebind_run(adapter, runtime, record, pane, confirmed=True)
                                except RoleProblem:
                                    observed_gen = None

                            def adopt_runtime(row):
                                if row != record:
                                    raise _rebind_hold('record_changed', 'The role record changed during reconciliation.')
                                row['orca_runtime'] = runtime
                                if row.get('provider_process') is None:
                                    row['provider_process'] = prov_id
                                if observed_gen is not None and type(rec_gen) is int and observed_gen > rec_gen:
                                    row['run_generation'] = observed_gen

                            if effect_check:
                                with _RoleLaunch(records, role, project, record, effect_check).guard():
                                    record = records.change_locked(role, project, adopt_runtime)
                            else:
                                record = records.change(role, project, adopt_runtime)
                            return _result('reconcile', role, project, record, code='reconciled_live', native_state='live')
            raise _rebind_hold('old_pane_unverified', 'The recorded handle is still listed. Its exit is unproved.')
        pending = record.get('pending')
        legacy = (isinstance(pending, dict) and pending.get('kind') == 'role_launch'
                  and pending.get('action') == 'bring-back' and 'run_holder' not in pending)
        restored = runtime != record.get('orca_runtime')
        route, session = _route(record.get('effective_route')), record.get('provider_session')
        current_boot, prior_boot = st.boot_id(), record.get('boot_id')
        boot_changed = (
            boot_only and isinstance(prior_boot, str) and isinstance(current_boot, str)
            and UUID_RE.fullmatch(prior_boot) is not None and UUID_RE.fullmatch(current_boot) is not None
            and prior_boot != current_boot
        )
        if (record['state'] not in (('running', 'parked', 'starting') if legacy else ('running', 'parked', 'retired'))
                or (pending is not None and not legacy) or record.get('session_conflict')
                or record.get('host') != 'local' or (record.get('boot_id') != current_boot and not boot_changed)
                or record.get('project') != project or record.get('worktree') != place['worktree']
                or record.get('branch') != place['branch'] or not RUN.fullmatch(str(record.get('run')))
                or not isinstance(session, str) or not SESSION.fullmatch(session)
                or record.get('requested_provider_session') not in (None, session)
                or route is None or route['agent'] not in ('claude', 'codex')
                or record.get('requested_route') != route or record.get('effective_route') != route
                or not isinstance(record.get('runtime_history', []), list)):
            raise _rebind_hold('record_unverified', 'The role lacks an exact retained local binding on this boot.')

        if same_pane:
            row = rows[old]
            if (not row['connected'] or row.get('orphaned') is not False
                    or not all(isinstance(row.get(key), str) and row[key] for key in _REBIND_PANE_KEYS)
                    or route['agent'] != 'claude' or not isinstance(record.get('status_nonce'), str)
                    or not NONCE_RE.fullmatch(record['status_nonce'])):
                raise _rebind_hold('pane_unverified', 'The recorded Director pane does not prove a fenced relaunch.')
            pane = {key: row[key] for key in _REBIND_PANE_KEYS}
        else:
            pane = _rebind_pane(rows, record)
        pane_key = pane['tabId'] + ':' + pane['leafId']
        if same_pane and record.get('pane_key') not in (None, pane_key):
            raise _rebind_hold('pane_unverified', 'The live Director pane key differs from the recorded pane key.')
        proof_record = record
        generation = record.get('run_generation')
        attempt_nonce = None
        allow_later_generation = legacy and role == 'lead'
        legacy_binding = None
        if legacy:
            receipt = pending.get('pane')
            generation = pending.get('run_generation')
            attempt_nonce = pending.get('attempt')
            if (pending.get('previous') != runtime_binding(record) or pending.get('runtime') != runtime
                    or pending.get('run') != record['run'] or type(generation) is not int or generation < 0
                    or record.get('run_generation', generation) != generation
                    or ('attempt' in pending and not NONCE_RE.fullmatch(str(attempt_nonce)))
                    or not isinstance(receipt, dict)
                    or receipt.get('orca_runtime') != runtime or receipt.get('worktree') != place['worktree']
                    or not _exact_role_pane(pane, receipt) or not _role_create_claims_match(receipt, pane)):
                raise _rebind_hold('pending_unverified', 'The pending bring-back has no exact matching pane receipt.')
            run, _ = _rebind_read(adapter, 'orchestration', 'run-show', '--id', record['run'], runtime=runtime)
            run_row = run.get('run')
            legacy_binding = _role_run_binding(run_row, record['run'])
            valid_legacy = (
                legacy_binding in ((None, generation), (old, generation))
                or (legacy_binding is not None and legacy_binding[0] == pane['handle']
                    and run_row.get('coordinator_pane_key') in (None, pane_key)
                    and (legacy_binding[1] > generation if allow_later_generation
                         else legacy_binding[1] == generation + 1))
            )
            if not valid_legacy:
                if legacy_binding is None:
                    detail = 'unverified Run binding'
                elif (legacy_binding[0] == pane['handle']
                      and run_row.get('coordinator_pane_key') not in (None, pane_key)):
                    detail = f'holder={legacy_binding[0]}, generation={legacy_binding[1]}, pane_key mismatch'
                else:
                    detail = f'holder={legacy_binding[0] or "unbound"}, generation={legacy_binding[1]}'
                expected = f'{pane["handle"]}/>{generation}' if allow_later_generation else f'{pane["handle"]}/{generation + 1}'
                raise _rebind_hold(
                    'run_conflict',
                    f'The Run does not match the saved bring-back generation '
                    f'(saved={generation}, expected={expected}, observed={detail}).',
                )

        def check_restored_panes():
            if legacy or restored:
                # Orca projects only some saved tabs into terminal.list. A missing row alone
                # cannot prove that the recorded handle is gone.
                shown = _local_role_call(adapter, 'terminal', 'show', '--terminal', old)
                if (shown.get('ok') is not False or shown.get('outage') is not False
                        or shown.get('code') != 'terminal_handle_stale' or _reply_runtime(shown) != runtime):
                    raise _rebind_hold('old_pane_unverified', 'Orca did not prove the previous role handle stale.')
            if (legacy or restored or same_pane) and not _only_listed_role_tab(adapter, runtime, pane):
                raise _rebind_hold('ambiguous', 'There is another listed or unproved pane in the role workspace.')

        check_restored_panes()
        if pane['agentIdentity'] != route['agent']:
            raise _rebind_hold('route_mismatch', 'The replacement pane reports a different agent.')
        instance = _rebind_endpoint(adapter, runtime, pane, record['branch'], pane_key=pane_key)
        prior_exited = True if boot_changed else _rebind_prior_exited(record)
        # Cross-runtime restored panes (after a dev.orca.maintain restart/update) may come back
        # unfenced (`claude --resume <session>` without OM_BROWSER_SCOPE or MCP flags); still require
        # exact provider session, worktree, branch, Run, single tab, and Orca ancestry.
        allow_unfenced = restored and not legacy
        provider_checks = {'role': role, 'allow_missing_scope': role == 'lead' and not legacy}
        if allow_unfenced:
            provider_checks['allow_unfenced'] = True
        process, arguments = _reopened_provider(pane, **provider_checks)
        fenced_relaunch = same_pane
        if (same_pane or (director_relaunch and role == 'director' and restored and not legacy and prior_exited
                          and route['agent'] == 'claude' and isinstance(record.get('status_nonce'), str)
                          and NONCE_RE.fullmatch(record['status_nonce']))):
            expected = _role_launch_record('bring-back', record, place, route, session, record['status_nonce'])
            observed_args = (without_codex_folder_args(arguments, place['worktree'])
                             if role == 'lead' and route['agent'] == 'codex' else arguments)
            fenced_relaunch = observed_args[1:] == provider_argv(expected)[1:]
            if not fenced_relaunch and route['agent'] == 'claude':
                fenced_relaunch = arguments[1:] == _claude_provider_args(
                    expected, provider_launch_projection(expected), status_interval=LEGACY_STATUSLINE_REFRESH_SECONDS)
            if same_pane and not fenced_relaunch:
                raise _rebind_hold('launch_unverified', 'The live Director does not carry the verified relaunch arguments.')
            if fenced_relaunch and allow_unfenced:
                allow_unfenced = False
                del provider_checks['allow_unfenced']
                if _reopened_provider(pane, **provider_checks) != (process, arguments):
                    raise _rebind_hold('pane_changed', 'The relaunched Director changed during verification.')
        if legacy:
            if attempt_nonce is None and route['agent'] == 'claude':
                attempt_nonce = _legacy_claude_status_nonce(record, arguments)
            if attempt_nonce is not None:
                proof_record = dict(record, status_nonce=attempt_nonce)
        _rebind_provider_route(adapter, runtime, pane, arguments, process, proof_record, route,
                               resumed=legacy or fenced_relaunch, allow_unfenced=allow_unfenced)
        lead_mail_missing = False
        if (role, project, route['agent']) == ('lead', 'os', 'claude'):
            from om_lead_mail import launch_has_hooks
            lead_mail_missing = not launch_has_hooks(arguments)
        if legacy and (type(generation) is not int or generation < 0):
            raise _rebind_hold('run_conflict', 'The restored role lacks an exact saved Run generation.')
        if ((same_pane or restored and not legacy and generation is not None)
                and (type(generation) is not int or generation < 0)):
            raise _rebind_hold('run_conflict', 'The restored role has an invalid saved Run generation.')

        def check_panes():
            latest, _ = _rebind_inventory(adapter, runtime)
            if same_pane:
                changed = any(latest.get(old, {}).get(key) != value for key, value in pane.items())
            else:
                changed = old in latest or _rebind_pane(latest, record) != pane
            if changed:
                raise _rebind_hold('pane_changed', 'The previous or replacement pane changed during reconciliation.')
            check_restored_panes()

        if records.get(role, project, include_unstarted=True, strict=True) != record:
            raise _rebind_hold('record_changed', 'The role record changed during reconciliation.')
        if not _rebind_run(adapter, runtime, record, pane, allow_retained_current=fenced_relaunch):
            if legacy or same_pane:
                raise _rebind_hold('run_unbound', 'The provider pane is verified, but the retained Run is not bound to it.')
            if route['agent'] == 'codex' and not record.get('status_nonce'):
                raise _rebind_hold('process_unverified', 'Inspect the legacy Codex process before binding its retained Run.')
            check_panes()
            if fenced_relaunch:
                _rebind_prior_exited(record)
                if _rebind_run(adapter, runtime, record, pane, allow_retained_current=True):
                    raise _rebind_hold('run_conflict', 'The retained Run binding changed during reconciliation.')
            # Bind the retained Run only. The native receipt alone never proves current caller authority.
            try:
                attempt = _RoleLaunch(records, role, project, record, effect_check)
                if not effect_check:
                    with attempt.guard():
                        pass  # A manual reconcile compares the record here, but never holds the store over Orca.
                with attempt.guard() if effect_check else contextlib.nullcontext():
                    # The Run and then the pane, read again right at the one write that would detach another Run.
                    if not _rebind_run(adapter, runtime, record, pane, allow_retained_current=fenced_relaunch):
                        adapter.orca('orchestration', 'run-use', '--id', record['run'], '--from', pane['handle'],
                                     '--environment', 'local', write=True, timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                pass  # A lost receipt may still have bound the Run. Read it back before recording anything.
        check_panes()
        if (_rebind_endpoint(adapter, runtime, pane, record['branch'], pane_key=pane_key) != instance
                or _reopened_provider(pane, **provider_checks) != (process, arguments)):
            raise _rebind_hold('pane_changed', 'The previous or replacement pane changed during reconciliation.')
        orca_session_id = _rebind_provider_route(adapter, runtime, pane, arguments, process, proof_record, route,
                                                 resumed=legacy or fenced_relaunch, allow_unfenced=allow_unfenced)
        run_generation = _rebind_run(adapter, runtime, record, pane, confirmed=True)
        if allow_later_generation:
            if run_generation <= generation or legacy_binding != (pane['handle'], run_generation):
                initial = (f'{legacy_binding[0] or "unbound"}@{legacy_binding[1]}'
                           if legacy_binding is not None else 'unverified')
                raise _rebind_hold(
                    'run_conflict',
                    f'The pending lead Run binding changed or is not later than the saved bring-back generation '
                    f'(saved={generation}, initial={initial}, observed={pane["handle"]}@{run_generation}).',
                )
        elif legacy and run_generation != generation + 1:
            raise _rebind_hold('run_conflict', 'The restored holder does not have the next saved Run generation.')
        elif (restored or same_pane) and generation is not None and run_generation < generation:
            raise _rebind_hold('run_conflict', 'The restored holder has an older Run generation than recorded.')
        if fenced_relaunch:
            _rebind_prior_exited(record)

        def adopt(row):
            if row != record:
                raise _rebind_hold('record_changed', 'The role record changed during reconciliation.')
            now = time.time()
            prior = runtime_binding(row)
            row.update(terminal=pane['handle'], incarnation=pane['incarnationId'], state='running',
                       orca_runtime=runtime, run_generation=run_generation, provider_process=process, route_observation=now,
                       session_observation={'id': session, 'source': 'provider_process',
                                            'terminal': pane['handle'], 'incarnation': pane['incarnationId']},
                       **({'boot_id': current_boot} if boot_changed else {}),
                       **({'orca_session_id': orca_session_id} if orca_session_id else {}))
            if legacy:
                row['pending'] = None
                if attempt_nonce is not None:
                    row['status_nonce'] = attempt_nonce
            row.pop('exit_proof', None)
            if lead_mail_missing:
                row['lead_mail_hook_missing'] = st.digest(runtime_binding(row))
            else:
                row.pop('lead_mail_hook_missing', None)
            history = row.setdefault('runtime_history', [])
            # Consumers of `prior` use it as exit proof. Keep an unproved predecessor for audit only.
            predecessor = 'prior' if prior_exited else 'previous'
            history.append({'kind': 'rebind', 'reason': 'retained_provider_session', 'observed_at': now,
                            predecessor: prior, 'current': runtime_binding(row)})
            del history[:-16]

        if effect_check:
            with _RoleLaunch(records, role, project, record, effect_check).guard():
                updated = records.change_locked(role, project, adopt)
        else:
            updated = records.change(role, project, adopt)
    except RoleProblem as held:
        latest = _latest_first_launch_record(records, record)
        result = _result('reconcile', role, project, latest, outcome=held.outcome, code=held.code, message=held.message)
        return dict(result, fenced=held.code) if held.refused else result
    except (OSError, ValueError, st.StoreError):
        latest = _latest_first_launch_record(records, record)
        return _result('reconcile', role, project, latest, outcome='held', code='rebind_record_unavailable',
                       message='The protected role binding could not be read or written.')
    return _result('reconcile', role, project, updated, code='reconciled_rebound', native_state='live')


_SHELL_EXECUTABLES = frozenset({'bash', 'zsh', 'sh', 'dash', 'fish'})
_INTERACTIVE_SHELL_FLAGS = frozenset({'-l', '--login', '-i', '--interactive'})
_MAX_SCAN_FDS = 4096


def _is_trusted_shell(path: pathlib.Path, argv: list[str]) -> bool:
    """Verify a process is an interactive login shell from a root-owned system binary."""
    if not argv or not isinstance(argv[0], str) or not argv[0]:
        return False
    exe_arg = argv[0][1:] if argv[0].startswith('-') else argv[0]
    if not exe_arg or pathlib.Path(exe_arg).name not in _SHELL_EXECUTABLES:
        return False
    if any(word not in _INTERACTIVE_SHELL_FLAGS for word in argv[1:]):
        return False
    target = os.readlink(path / 'exe')
    if target.endswith(' (deleted)'):
        return False
    resolved = pathlib.Path(target).resolve(strict=True)
    if resolved.parent not in (pathlib.Path('/usr/bin'), pathlib.Path('/bin')) or resolved.name not in _SHELL_EXECUTABLES:
        return False
    expected = resolved.lstat()
    if not stat.S_ISREG(expected.st_mode) or expected.st_uid != 0 or expected.st_mode & 0o022:
        return False
    actual = (path / 'exe').stat()
    return (actual.st_dev, actual.st_ino) == (expected.st_dev, expected.st_ino)


def _read_bounded_nul_words(path: pathlib.Path, limit: int, *, allow_empty: bool = False) -> list[str]:
    with path.open('rb') as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('Oversized process field.')
    if not raw:
        if allow_empty:
            return []
        raise ValueError('Empty process field.')
    if raw.endswith(b'\0'):
        raw = raw[:-1]
    return [os.fsdecode(word) for word in raw.split(b'\0')]


_PROVIDER_PROGRAMS = frozenset({'claude', 'codex', 'codex.js', 'agy', 'antigravity', 'launch-agy'})


def runs_provider(path: pathlib.Path, *, in_argv: bool) -> bool:
    """Whether this process, which names a conversation, is a provider and so holds it.

    A shell, grep or OS command that only names the ID, or writes a file below a folder of that name, holds nothing:
    every seat's own shells do that. Codex starts under node, so a node that has the ID `in_argv` counts. A process that
    cannot be read raises OSError, and the caller counts it as alive."""
    exe = os.readlink(path / 'exe').removesuffix(' (deleted)')
    with (path / 'cmdline').open('rb') as stream:
        first, script = [*(os.path.basename(os.fsdecode(word)) for word in stream.read(4096).split(b'\0')[:2]), ''][:2]
    names = {os.path.basename(exe), first}
    if '/claude/versions/' in exe:
        return first not in ('ugrep', 'bfs', 'rg')  # Claude's own search tools are the same file under another name.
    if 'node' in names and in_argv or '/agy/versions/' in exe:
        return True
    if names & {'node', 'sh', 'bash', 'dash'}:
        names.add(script)
    return bool(names & _PROVIDER_PROGRAMS)


def _idle_claude_service(path: pathlib.Path, row: dict, session: str | None, *, proc, budget) -> bool:
    """Whether this process is only Claude's own background service, a spare of it, or a session it opened without work.

    They run below a tab's Claude with the tab's names in their environment, on another terminal or none, and stay when
    that Claude ends. One with the seat's `session` is a copy, and one that was given work may be the seat itself, moved:
    neither is idle. What cannot be read raises, or is not idle, so it counts as alive."""
    from om_orca_restart import MAX_ARGV

    read = budget.call
    words = read(_read_bounded_nul_words, path / 'cmdline', MAX_ARGV)
    host = lambda argv: '--bg-pty-host' in argv[1:3]  # noqa: E731
    daemon, spare = words[1:3] == ['daemon', 'run'], '--bg-spare' in words[1:3]
    if not (daemon or spare or host(words) or '--session-id' in words):
        return False
    try:
        if read(provider_process, row['pid'], proc=proc) != {key: row[key] for key in ('pid', 'start_ticks')}:
            return False
    except RecordError:
        return False
    if session and any(session.lower() in word.lower() for word in words):
        return False
    if daemon or host(words):
        return True
    if not host(read(_read_bounded_nul_words, proc / str(row['parent']) / 'cmdline', MAX_ARGV)):
        return False
    for base in (c.HOME / '.local/state/claude', c.HOME / '.claude'):
        try:
            job = json.loads(read((base / 'sessions' / f"{row['pid']}.json").read_text))
        except FileNotFoundError:
            continue
        return (isinstance(job, dict) and (job.get('pid'), job.get('procStart'), job.get('kind')) == (
            row['pid'], row['start_ticks'], 'bg') and job.get('sessionId') not in (None, session) and not job.get('promptedAt'))
    return spare    # A spare gets its session file only when it is taken.


def _cmdline_holds_session(path: pathlib.Path, session_lower: bytes, *, budget) -> bool:
    """Search the whole argv within the census deadline without retaining it."""
    overlap = len(session_lower) - 1
    with budget.call(path.open, 'rb') as stream:
        chunk = budget.call(stream.read, 65536)
        if not chunk:
            raise ValueError('Empty process command line.')
        tail = b''
        while chunk:
            window = tail + chunk.lower()
            if session_lower in window:
                return True
            tail = window[-overlap:]
            chunk = budget.call(stream.read, 65536)
    return False


def _dead_owner_process_ok(path: pathlib.Path, pid: int, raw_stat: str) -> bool:
    fields = raw_stat.rpartition(')')[2].split()
    if (len(fields) < 20 or not raw_stat.startswith(f'{pid} (')
            or not re.fullmatch(r'[0-9]+', fields[19])
            or fields[0] not in ('Z', 'X', 'x') or fields[17] != '1'):
        return False
    try:
        if [entry.name for entry in (path / 'task').iterdir()] != [str(pid)]:
            return False
        latest = (path / 'stat').read_text()
    except (FileNotFoundError, ProcessLookupError):
        try:
            path.stat()
        except (FileNotFoundError, ProcessLookupError):
            return True
        return False
    latest_fields = latest.rpartition(')')[2].split()
    return (len(latest_fields) >= 20 and latest.startswith(f'{pid} (')
            and latest_fields[19] == fields[19] and latest_fields[0] in ('Z', 'X', 'x')
            and latest_fields[17] == '1')


def _verify_census_exit(pid, start_ticks, *, proc, budget, owner_uid=None, exiting=None):
    """An unreadable leader is absent only when its entire thread group is gone."""
    path = proc / str(pid)
    if start_ticks is None and owner_uid is not None:
        try:
            if budget.call(path.stat).st_uid != owner_uid:
                return
        except (FileNotFoundError, ProcessLookupError):
            return
        except PermissionError:
            error = RecordError('The exiting census process could not be read.')
            error.census = f'pid={pid} field=stat cause=permission_denied'
            raise error from None
    try:
        raw = budget.call((path / 'stat').read_text)
    except (FileNotFoundError, ProcessLookupError):
        try:
            budget.call(path.stat)
        except (FileNotFoundError, ProcessLookupError):
            return
        except PermissionError:
            error = RecordError('The exiting census process could not be read.')
            error.census = f'pid={pid} field=stat cause=permission_denied'
            raise error from None
        error = RecordError('The exiting census process could not be read.')
        error.census = f'pid={pid} field=stat cause=unreadable'
        raise error from None
    except PermissionError:
        error = RecordError('The exiting census process could not be read.')
        error.census = f'pid={pid} field=stat cause=permission_denied'
        raise error from None
    fields = raw.rpartition(')')[2].split()
    if len(fields) < 20 or (start_ticks is not None and fields[19] != start_ticks):
        error = RecordError('The census process changed during exit verification.')
        error.census = f'pid={pid} field=stat cause=identity_changed'
        raise error
    try:
        dead_ok = budget.call(_dead_owner_process_ok, path, pid, raw)
    except PermissionError:
        error = RecordError('The exiting census process group could not be read.')
        error.census = f'pid={pid} field=threads cause=permission_denied'
        raise error from None
    if not dead_ok:
        if exiting is not None and fields[0] in ('Z', 'X', 'x') and re.fullmatch(r'[0-9]+', fields[19]):
            exiting.append((path, pid, fields[19]))
            return
        error = RecordError('An exiting census process still has live threads.')
        error.census = f'pid={pid} field=threads cause=live_threads'
        raise error


def _known_session_identities(record: dict) -> set[tuple[int, int]]:
    session = record.get('provider_session')
    worktree = record.get('worktree')
    if not isinstance(session, str) or not SESSION.fullmatch(session):
        return set()
    candidates = []
    if isinstance(worktree, str) and worktree:
        directory = re.sub(r'[^A-Za-z0-9]', '-', worktree)
        candidates.extend((
            c.HOME / '.local/state/claude/projects' / directory / (session + '.jsonl'),
            c.HOME / '.claude/projects' / directory / (session + '.jsonl'),
        ))
    with contextlib.suppress(OSError):
        candidates.extend(CODEX_SESSIONS.glob('*/*/*/rollout-*-' + session + '.jsonl'))
    identities = set()
    for path in candidates:
        try:
            info = path.lstat()
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            identities.add((info.st_dev, info.st_ino))
    return identities


def _user_manager_scope(uid):
    return f'0::/user.slice/user-{uid}.slice/user@{uid}.service/init.scope\n'


_PHONE_CONTAINER_CGROUP_PREFIX = '/system.slice/om-phone.service/'
_MACHINE_SCOPE = re.compile(r'/machine\.slice/machine-(?:[A-Za-z0-9_.:-]|\\x[0-9a-fA-F]{2})+\.scope(?:/|$)')
_CONTAINER_CGROUP_MAX_BYTES = 1024
_CONTAINER_STATUS_MAX_BYTES = 16384


def _read_bounded_proc_text(path: pathlib.Path, limit: int, *, strict_ascii: bool = True) -> str:
    with path.open('rb') as stream:
        raw = stream.read(limit + 1)
    if not raw or len(raw) > limit or b'\0' in raw:
        raise ValueError('Invalid process field.')
    return raw.decode('ascii') if strict_ascii else raw.decode('utf-8', 'replace')


def _parse_container_cgroup(raw: str) -> str | None:
    lines = raw.splitlines()
    if len(lines) != 1 or not lines[0].startswith('0::'):
        return None
    cg = lines[0][3:]
    if not cg.startswith(_PHONE_CONTAINER_CGROUP_PREFIX) and not _MACHINE_SCOPE.match(cg):
        return None
    parts = cg.split('/')[1:]
    if any(not part or part in ('.', '..') or any(ord(ch) < 33 or ord(ch) >= 127 for ch in part) for part in parts):
        return None
    return cg


def _parse_nested_nspid(raw: str, pid: int) -> tuple[str, ...] | None:
    hits = [line for line in raw.splitlines() if line.startswith('NSpid:')]
    if len(hits) != 1:
        return None
    tokens = hits[0].split()
    if len(tokens) < 3 or tokens[0] != 'NSpid:':
        return None
    pids = tuple(tokens[1:])
    if pids[0] != str(pid) or any(not (word.isascii() and word.isdecimal()) or int(word) < 1 for word in pids):
        return None
    return pids


def _stat_identity(path: pathlib.Path, pid: int, *, allow_exiting: bool = False) -> dict:
    if not allow_exiting:
        return process_stat(pid, proc=path.parent)
    info = path.stat()
    raw = (path / 'stat').read_text()
    fields = raw.rpartition(')')[2].split()
    if len(fields) < 20 or not raw.startswith(f'{pid} (') or not (fields[19].isascii() and fields[19].isdecimal()):
        raise RecordError('Malformed /proc stat')
    return {'pid': pid, 'uid': info.st_uid, 'parent': int(fields[1]), 'start_ticks': fields[19]}


def is_phone_container_process(path, row=None, *, budget=None, allow_exiting: bool = False) -> bool:
    """Require a phone service or machine scope and a stable nested PID namespace for this process."""
    from om_coordinator_launch import Refused

    proc_path = pathlib.Path(path)
    if not (proc_path.name.isascii() and proc_path.name.isdecimal()) or int(proc_path.name) <= 1:
        return False
    pid = int(proc_path.name)
    proc_root = proc_path.parent
    read = budget.call if budget is not None else (lambda fn, *args, **kwargs: fn(*args, **kwargs))
    try:
        cgroup = _parse_container_cgroup(read(_read_bounded_proc_text, proc_path / 'cgroup', _CONTAINER_CGROUP_MAX_BYTES))
        if cgroup is None:
            return False
        if row is None:
            row = read(_stat_identity, proc_path, pid, allow_exiting=allow_exiting)
        elif row.get('pid') != pid or not (str(row.get('start_ticks', '')).isascii()
                                            and str(row.get('start_ticks', '')).isdecimal()):
            return False
        ns_pids = _parse_nested_nspid(
            read(_read_bounded_proc_text, proc_path / 'status', _CONTAINER_STATUS_MAX_BYTES, strict_ascii=False), pid,
        )
        if ns_pids is None:
            return False
        target_ns = None
        try:
            target_ns = read(os.readlink, proc_path / 'ns/pid')
        except PermissionError:
            # A protected link still leaves the kernel's nested NSpid list, checked again below.
            pass
        except (FileNotFoundError, ProcessLookupError):
            if (not cgroup.startswith(_PHONE_CONTAINER_CGROUP_PREFIX)
                    or read(os.path.lexists, proc_root / 'self/ns/pid')):
                return False
        else:
            host_ns = read(os.readlink, proc_root / 'self/ns/pid')
            if not (target_ns.startswith('pid:[') and host_ns.startswith('pid:[') and target_ns != host_ns):
                return False
        if _parse_container_cgroup(
                read(_read_bounded_proc_text, proc_path / 'cgroup', _CONTAINER_CGROUP_MAX_BYTES)) != cgroup:
            return False
        if _parse_nested_nspid(
                read(_read_bounded_proc_text, proc_path / 'status', _CONTAINER_STATUS_MAX_BYTES, strict_ascii=False),
                pid) != ns_pids:
            return False
        if target_ns is not None and read(os.readlink, proc_path / 'ns/pid') != target_ns:
            return False
        current = read(_stat_identity, proc_path, pid, allow_exiting=allow_exiting)
        keys = ('pid', 'uid', 'parent', 'start_ticks') if 'parent' in row else ('pid', 'uid', 'start_ticks')
        return all(current[key] == row[key] for key in keys)
    except (OSError, ValueError, UnicodeDecodeError, RecordError, Refused):
        return False


def _is_standing_user_manager(path, row, identity, *, budget):
    pid, uid = row['pid'], row['uid']
    if row['parent'] != 1 or identity != {'pid': pid, 'start_ticks': row['start_ticks']}:
        return False
    try:
        read = budget.call
        argv = read(_read_bounded_nul_words, path / 'cmdline', 128)
        executable = pathlib.PurePosixPath('/usr/lib/systemd', 'systemd')
        if argv != [str(executable), '--user']:
            return False
        if read(_read_bounded_nul_words, path / 'cgroup', 1024) != [_user_manager_scope(uid)]:
            return False
        current = read(process_stat, pid, proc=path.parent)
        return all(current[key] == row[key] for key in ('pid', 'uid', 'parent', 'start_ticks'))
    except (OSError, ValueError):
        return False


def _is_standing_pam_helper(path, row, manager, *, budget):
    if manager is None or any(row[key] != manager['pid'] for key in ('parent', 'session', 'group')):
        return False
    try:
        if int(row['start_ticks']) <= int(manager['start_ticks']):
            return False
        read = budget.call
        if (read(_read_bounded_nul_words, path / 'comm', 64) != ['(sd-pam)\n']
                or read(_read_bounded_nul_words, path / 'cmdline', 128) != ['(sd-pam)']
                or read(_read_bounded_nul_words, path / 'cgroup', 1024) != [_user_manager_scope(row['uid'])]):
            return False
        parent = read(process_stat, manager['pid'], proc=path.parent, include_session=True)
        if (parent['uid'] != row['uid'] or parent['session'] != row['session'] or parent['group'] != row['group']
                or not _is_standing_user_manager(path.parent / str(manager['pid']), parent, manager, budget=budget)):
            return False
        current = read(process_stat, row['pid'], proc=path.parent, include_session=True)
        return all(current[key] == row[key] for key in ('pid', 'uid', 'parent', 'start_ticks', 'session', 'group'))
    except (OSError, ValueError):
        return False


def _is_standing_ssh_stub(path, row, sessions, *, budget):
    parent = row['parent']
    pin = sessions.get(str(parent)) if sessions else None
    if not pin or row['session'] != parent or row['group'] != parent:
        return False
    read = budget.call
    try:
        if read(_read_bounded_nul_words, path / 'comm', 64) != ['sshd-session\n']:
            return False
        argv = read(_read_bounded_nul_words, path / 'cmdline', 512)
        scope = f"0::/user.slice/user-{row['uid']}.slice/{pin['scope']}\n"
        title = re.escape(f'sshd-session: {c.OWNER}@') + r'(?:pts/[0-9]+|notty)'
        if (not argv or any(argv[1:]) or not re.fullmatch(title, argv[0], re.ASCII)
                or read(_read_bounded_nul_words, path / 'cgroup', 1024) != [scope]):
            return False
        leader = read(process_stat, parent, proc=path.parent, include_session=True)
        if (leader['uid'] != 0 or leader['start_ticks'] != pin['start_ticks']
                or leader['session'] != parent or leader['group'] != parent
                or int(row['start_ticks']) < int(leader['start_ticks'])):
            return False
        current = read(process_stat, row['pid'], proc=path.parent, include_session=True)
        return all(current[key] == row[key] for key in ('pid', 'uid', 'parent', 'start_ticks', 'session', 'group'))
    except (OSError, ValueError):
        return False


def _session_descriptor_claim(path, session, identities, *, budget, check_transcript):
    read = budget.call
    claim = False
    for index, fd in enumerate(read((path / 'fd').iterdir)):
        if index >= _MAX_SCAN_FDS:
            raise RecordError('The process descriptor inventory is too large.')
        try:
            target = read(os.readlink, fd)
        except (FileNotFoundError, ProcessLookupError):
            continue
        lowered = target.lower()
        if check_transcript:
            name = lowered.removesuffix(' (deleted)').rsplit('/', 1)[-1]
            if name == session + '.jsonl' or (name.startswith('rollout-') and name.endswith('-' + session + '.jsonl')):
                return True, True
        if session in lowered:
            claim = True
            if not check_transcript:
                break
        if identities and target.startswith('/') and not target.startswith(('/dev/', '/proc/', '/sys/')):
            try:
                info = read(fd.stat)
            except (FileNotFoundError, ProcessLookupError):
                continue
            if stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) in identities:
                return True, True
    return claim, False


def _exiting_group_is_unrelated(path, pid, start_ticks, *, budget, session, session_identities, worktree, seat_words) -> bool:
    """Whether an exiting process, read through a thread that still lives, carries nothing of the seat (#1335).

    The dead leader shows no environment, argv, cwd or descriptors, but every live thread of its group still does.
    Anything unreadable or empty is no proof. argv is read again last: once the threads drop their shared memory,
    an environment reads as empty or cut short."""
    read = budget.call
    session_bytes = session.lower().encode('ascii')
    try:
        for thread in read(lambda: list((path / 'task').iterdir())):
            if thread.name == str(pid):
                continue
            try:
                if (_cmdline_holds_session(thread / 'cmdline', session_bytes, budget=budget)
                        or read(os.readlink, thread / 'cwd') == worktree
                        or any(_session_descriptor_claim(thread, session.lower(), session_identities, budget=budget,
                                                         check_transcript=True))
                        or seat_words.intersection(read(_read_bounded_nul_words, thread / 'environ', 1024 * 1024))
                        or _cmdline_holds_session(thread / 'cmdline', session_bytes, budget=budget)):
                    return False
                fields = read((path / 'stat').read_text).rpartition(')')[2].split()
            except (FileNotFoundError, ProcessLookupError):
                continue
            return len(fields) >= 20 and fields[19] == start_ticks
    except (OSError, ValueError):
        pass
    return False


def _process_all_uids_foreign(path, owner_uid, *, budget) -> bool:
    """True only when /proc/PID/status proves real, effective, saved and fs UID all differ from owner_uid."""
    try:
        raw = budget.call(_read_bounded_proc_text, path / 'status', _CONTAINER_STATUS_MAX_BYTES, strict_ascii=False)
    except (OSError, ValueError, UnicodeDecodeError):
        return False
    uid_lines = [line for line in raw.split('\n') if line.startswith('Uid:')]
    if len(uid_lines) != 1 or not uid_lines[0].startswith('Uid:\t'):
        return False
    parts = uid_lines[0].split()
    if len(parts) != 5 or not all(part.isascii() and part.isdigit() for part in parts[1:]):
        return False
    return all(int(part) != owner_uid for part in parts[1:])


def _proc_v2_cgroup(path, *, budget) -> str | None:
    try:
        raw = budget.call(_read_bounded_proc_text, path / 'cgroup', _CONTAINER_STATUS_MAX_BYTES, strict_ascii=False)
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    lines = [line for line in raw.split('\n') if line]
    if len(lines) != 1 or not lines[0].startswith('0::/'):
        return None
    return lines[0][3:]


def _cgroup_proven_foreign(path, owner_uid, *, seat_cgroup, budget) -> bool:
    cg = _proc_v2_cgroup(path, budget=budget)
    if cg is None:
        return False
    blocked_prefixes = (f'/user.slice/user-{owner_uid}.slice', '/om.slice/om-workloads.slice')
    if seat_cgroup is not None:
        blocked_prefixes = (*blocked_prefixes, seat_cgroup)
    if any(cg == prefix or cg.startswith(prefix + '/') for prefix in blocked_prefixes):
        return False
    if 'orca-serve.service' in cg.split('/'):
        return False
    return True


def _lineage_proven_foreign(pid, owner_uid, *, recorded_pid, proc, budget) -> bool:
    """Walk every ancestor up to PID 1; True only if every step is live, readable, not recorded_pid, and all-UID foreign."""
    try:
        cur = budget.call(process_stat, int(pid), proc=proc)['parent']
    except (OSError, ValueError, RecordError):
        return False
    seen = {int(pid)}
    for _ in range(64):
        if cur == 1:
            return True
        if cur <= 0 or cur in seen:
            return False
        if recorded_pid is not None and cur == recorded_pid:
            return False
        seen.add(cur)
        ancestor_path = proc / str(cur)
        try:
            anc_before = budget.call(process_stat, cur, proc=proc)
        except (OSError, ValueError, RecordError):
            return False
        if not _process_all_uids_foreign(ancestor_path, owner_uid, budget=budget):
            return False
        try:
            anc_after = budget.call(process_stat, cur, proc=proc)
        except (OSError, ValueError, RecordError):
            return False
        if anc_after['start_ticks'] != anc_before['start_ticks'] or anc_after['parent'] != anc_before['parent']:
            return False
        cur = anc_after['parent']
    return False


def _provably_foreign_process(path, pid, start_ticks, owner_uid, *, recorded_pid, proc, budget) -> bool:
    """True only when the exact live process (verified before and after by start_ticks/parent), its cgroup, and its lineage to PID 1 are foreign."""
    if pid == recorded_pid:
        return False
    try:
        before = budget.call(_rebind_live_process, pid, proc=proc)
    except (OSError, ValueError, RecordError):
        return False
    if before is None or before['start_ticks'] != start_ticks:
        return False
    seat_cgroup = None
    if recorded_pid is not None:
        seat_cgroup = _proc_v2_cgroup(proc / str(recorded_pid), budget=budget)
        if seat_cgroup is None:
            return False
    if not _cgroup_proven_foreign(path, owner_uid, seat_cgroup=seat_cgroup, budget=budget):
        return False
    if not _process_all_uids_foreign(path, owner_uid, budget=budget):
        return False
    if not _lineage_proven_foreign(pid, owner_uid, recorded_pid=recorded_pid, proc=proc, budget=budget):
        return False
    if not _cgroup_proven_foreign(path, owner_uid, seat_cgroup=seat_cgroup, budget=budget):
        return False
    try:
        after = budget.call(_rebind_live_process, pid, proc=proc)
    except (OSError, ValueError, RecordError):
        return False
    return after is not None and after['start_ticks'] == start_ticks and after['parent'] == before['parent']


def _sanitize_diag_token(raw: str, limit: int) -> str:
    cleaned = re.sub(r'[^A-Za-z0-9._-]', '_', raw)[:limit]
    return cleaned or 'unknown'


def _standing_census_diag(proc: pathlib.Path, pid: int, start_ticks: str | None, *, budget) -> tuple[str, str]:
    """Report names only if the same process survived both diagnostic reads."""
    from om_coordinator_launch import Refused

    unknown = ('unknown', 'unknown')
    if not start_ticks or budget.clock() >= budget.deadline:
        return unknown
    pdir = proc / str(pid)
    try:
        raw_comm = budget.call((pdir / 'comm').read_text, encoding='ascii', errors='replace')
        comm = _sanitize_diag_token(raw_comm.removesuffix('\n'), 15)
    except (RoleProblem, Refused):
        return unknown
    except (OSError, ValueError, subprocess.TimeoutExpired):
        comm = 'unknown'
    try:
        group = _proc_v2_cgroup(pdir, budget=budget)
        current = budget.call(_stat_identity, pdir, pid, allow_exiting=True)
    except (OSError, ValueError, RoleProblem, Refused, subprocess.TimeoutExpired):
        return unknown
    if current['start_ticks'] != start_ticks:
        return unknown
    return comm, _sanitize_diag_token((group or '').rstrip('/').rsplit('/', 1)[-1], 20)


def _scan_owner_processes(*, proc: pathlib.Path, budget, session: str,
                          session_identities: set[tuple[int, int]], handle: str | None = None,
                          worktree: str | None = None, recorded_pid: int | None = None,
                          user_manager: dict | None = None, ssh_sessions: dict | None = None,
                          installer_process: dict | None = None, allow_argv_sleep: bool = True,
                          scan_state: dict | None = None, seat_words: set[str] | None = None) -> list[dict]:
    """Collect host-wide session claims and full metadata for plausible role processes."""
    from om_coordinator_launch import Refused
    from om_orca_restart import MAX_ENV

    read = budget.call
    if not stat.S_ISDIR(read(proc.stat).st_mode):
        raise RecordError('The provider process inventory is unavailable.')
    owner_uid = c.uidgid()[0]
    session_lower = session.lower()
    session_bytes = session_lower.encode('ascii')
    check_transcript = installer_process is not None
    retain_pipe_candidates = bool(installer_process and installer_process.get('output_pipe'))
    field = 'stat'

    def failure(message, pid, cause, start_ticks=None):
        error = RecordError(message)
        if cause in ('permission_denied', 'unreadable') and isinstance(pid, int) and pid > 0:
            comm, unit = _standing_census_diag(proc, pid, start_ticks, budget=budget)
            error.census = f'pid={pid} comm={comm} unit={unit} field={field} cause={cause}'
        else:
            error.census = f'pid={pid} field={field} cause={cause}'
        return error

    def dead_group(path, pid, raw_stat, start_ticks):
        try:
            return read(_dead_owner_process_ok, path, pid, raw_stat)
        except PermissionError:
            raise failure('The exiting owner process group could not be read.', pid, 'permission_denied', start_ticks) from None

    def read_details(path, pid):
        nonlocal field
        field = 'argv'
        argv_session_hit = _cmdline_holds_session(path / 'cmdline', session_bytes, budget=budget)
        field = 'cwd'
        cwd = read(os.readlink, path / 'cwd')
        field = 'fd'
        fd_session_hit, transcript = _session_descriptor_claim(
            path, session_lower, session_identities, budget=budget, check_transcript=check_transcript)
        # Retirement needs to rule out inherited handles as well as session holders.
        # Standing admission can skip metadata only after the host-wide claim checks.
        needs_metadata = (worktree is None or handle is not None or pid == recorded_pid or cwd == worktree
                          or argv_session_hit or fd_session_hit)
        environ, exe_info = (), None
        if needs_metadata:
            field = 'exe'
            exe_info = read((path / 'exe').stat)
            field = 'environ'
            environ = read(_read_bounded_nul_words, path / 'environ', MAX_ENV, allow_empty=True)
        field = 'stat'
        latest = read(process_stat, pid, proc=proc, include_session=True)
        return environ, argv_session_hit, cwd, exe_info, fd_session_hit, transcript, latest

    def still_owned(pid, start_ticks=None, *, owned=False, defer_exiting=False):
        current = read(_rebind_live_process, pid, proc=proc)
        if current is None:
            _verify_census_exit(
                pid, start_ticks, proc=proc, budget=budget,
                owner_uid=None if (start_ticks is not None or owned) else owner_uid,
                exiting=exiting if defer_exiting else None,
            )
            return False
        if start_ticks is not None and current['start_ticks'] != start_ticks:
            raise failure('An owner process changed during inspection.', pid, 'identity_changed')
        # The proc directory can appear root-owned after a dumpability change
        # even while the observed owner process remains alive.
        return start_ticks is not None or owned or current['uid'] == owner_uid

    entries = []
    exiting = []
    lazy_pins_loaded = False

    def is_pinned_host_process(path, row):
        nonlocal user_manager, ssh_sessions, lazy_pins_loaded
        if row['pid'] == recorded_pid:
            return False
        if (user_manager is None and ssh_sessions is None
                and not lazy_pins_loaded and proc == pathlib.Path('/proc')):
            lazy_pins_loaded = True
            user_manager, ssh_sessions = _owner_process_pins(proc, budget)
        return (_is_standing_user_manager(path, row, user_manager, budget=budget)
                or _is_standing_pam_helper(path, row, user_manager, budget=budget)
                or _is_standing_ssh_stub(path, row, ssh_sessions, budget=budget))

    for path in read(proc.iterdir):
        budget.entry()
        if not path.name.isdecimal() or int(path.name) <= 1:
            continue
        pid = int(path.name)
        field = 'stat'
        saw_owner = False
        try:
            try:
                info = read(path.stat)
                if info.st_uid != owner_uid:
                    continue
                saw_owner = True
                raw_stat = read((path / 'stat').read_text)
            except PermissionError:
                if not still_owned(pid, owned=saw_owner, defer_exiting=True):
                    continue
                info = read(path.stat)
                if not saw_owner and info.st_uid != owner_uid:
                    continue
                saw_owner = True
                raw_stat = read((path / 'stat').read_text)
        except (FileNotFoundError, ProcessLookupError, PermissionError) as error:
            if not still_owned(pid, owned=saw_owner, defer_exiting=True):
                continue
            cause = 'permission_denied' if isinstance(error, PermissionError) else 'unreadable'
            raise failure('A live process stat could not be read.', pid, cause) from None
        fields = raw_stat.rpartition(')')[2].split()
        if len(fields) < 20:
            raise failure('Malformed /proc stat.', pid, 'malformed')
        if fields[0] in ('Z', 'X', 'x'):
            field = 'threads'
            exiting_row = {'pid': pid, 'uid': info.st_uid, 'parent': int(fields[1]), 'start_ticks': fields[19]}
            if pid != recorded_pid and is_phone_container_process(path, exiting_row, budget=budget, allow_exiting=True):
                continue
            if not dead_group(path, pid, raw_stat, fields[19]):
                exiting.append((path, pid, fields[19]))
            continue
        row = {
            'pid': pid, 'uid': info.st_uid, 'parent': int(fields[1]), 'start_ticks': fields[19],
            'group': int(fields[2]), 'session': int(fields[3]), 'tty': int(fields[4]), 'foreground': int(fields[5]),
        }
        if pid != recorded_pid and is_phone_container_process(path, row, budget=budget):
            continue
        # The PAM helper stays in the pinned manager's kernel session and group.
        # User-unit payloads run in their own sessions. The delegated cgroup
        # and argv alone cannot rule out a seat competitor.
        if (pid != recorded_pid
                and (_is_standing_user_manager(path, row, user_manager, budget=budget)
                     or _is_standing_pam_helper(path, row, user_manager, budget=budget)
                     or _is_standing_ssh_stub(path, row, ssh_sessions, budget=budget))):
            continue
        pid_slept = False
        try:
            try:
                details = read_details(path, pid)
            except (OSError, ValueError, Refused) as error:
                installer_retry = _installer_lineage(row, installer_process, budget=budget, proc=proc)
                argv_retry = field == 'argv' and not isinstance(error, PermissionError)
                if not (installer_retry or argv_retry or isinstance(error, (
                        FileNotFoundError, ProcessLookupError, PermissionError))):
                    raise
                if not still_owned(pid, row['start_ticks'], defer_exiting=True):
                    continue
                if (isinstance(error, PermissionError)
                        and (is_pinned_host_process(path, row)
                             or _provably_foreign_process(path, pid, row['start_ticks'], owner_uid,
                                                          recorded_pid=recorded_pid, proc=proc, budget=budget))):
                    continue
                if (installer_retry or argv_retry) and allow_argv_sleep:
                    # An exiting process may lose its argv before the thread group is gone.
                    read(time.sleep, min(0.05, budget.remaining() / 4))
                    pid_slept = True
                    if scan_state is not None:
                        scan_state['sleeps'] += 1
                    if not still_owned(pid, row['start_ticks'], defer_exiting=False):
                        continue
                details = read_details(path, pid)
            environ, argv_session_hit, cwd, exe_info, fd_session_hit, transcript, latest = details
        except (FileNotFoundError, ProcessLookupError, Refused):
            if not still_owned(pid, row['start_ticks'], defer_exiting=not pid_slept):
                continue
            raise failure('A live owner process could not be inspected.', pid, 'unreadable', row['start_ticks']) from None
        except RecordError as error:
            if str(error) == 'Process exited' and not still_owned(pid, row['start_ticks'], defer_exiting=not pid_slept):
                continue
            if not hasattr(error, 'census'):
                error.census = f'pid={pid} field={field} cause=unverified'
            raise
        except (OSError, ValueError) as error:
            if not still_owned(pid, row['start_ticks'], defer_exiting=not pid_slept):
                continue
            if (isinstance(error, PermissionError)
                    and (is_pinned_host_process(path, row)
                         or _provably_foreign_process(path, pid, row['start_ticks'], owner_uid,
                                                      recorded_pid=recorded_pid, proc=proc, budget=budget))):
                continue
            cause = 'permission_denied' if isinstance(error, PermissionError) else 'unreadable'
            raise failure('A live owner process could not be inspected.', pid, cause, row['start_ticks']) from None
        if (latest['pid'], latest['uid'], latest['start_ticks']) != (row['pid'], row['uid'], row['start_ticks']):
            raise failure('An owner process changed during inspection.', pid, 'identity_changed')
        if exe_info is None:
            if retain_pipe_candidates:
                # Upstream filters need not make any role or worktree claim.
                entries.append({'path': path, 'row': latest, 'exe_id': None, 'holds_transcript': False})
            continue
        handles = [word.partition('=')[2] for word in environ if word.startswith('ORCA_TERMINAL_HANDLE=')]
        pane_keys = [word.partition('=')[2] for word in environ if word.startswith('ORCA_PANE_KEY=')]
        entries.append({
            'path': path, 'row': row, 'cwd': cwd, 'exe_id': (exe_info.st_dev, exe_info.st_ino),
            'environ': environ, 'handles': handles, 'pane_keys': pane_keys,
            'holds_session': fd_session_hit or argv_session_hit, 'holds_handle': bool(handle and handle in handles),
            'session_in_argv': argv_session_hit,
            'holds_transcript': transcript,
        })

    exiting_state = scan_state if scan_state is not None else {'sleeps': 0, 'exiting_slept': False}
    while exiting:
        if exiting_state['sleeps'] >= _STANDING_CENSUS_RETRIES:
            if seat_words and worktree is not None and not retain_pipe_candidates:
                # A record can lack its pane key; the seat's own provider, read above, carries both names.
                seat_words = seat_words.union(
                    word for entry in entries if entry['row']['pid'] == recorded_pid for word in entry.get('environ', ())
                    if word.startswith(('ORCA_TERMINAL_HANDLE=', 'ORCA_PANE_KEY=')))
                exiting = [group for group in exiting if group[1] == recorded_pid or not _exiting_group_is_unrelated(
                    *group, budget=budget, session=session, session_identities=session_identities,
                    worktree=worktree, seat_words=seat_words)]
                if not exiting:
                    break
            _, pid, _ = exiting[0]
            field = 'threads'
            raise failure('A dead owner process leader still has live threads.', pid, 'live_threads')
        # A leader can exit before its threads finish. Recheck all such groups
        # after the rest of the census, with bounded short graces inside the same deadline.
        read(time.sleep, min(0.05, budget.remaining() / 4))
        exiting_state['sleeps'] += 1
        exiting_state['exiting_slept'] = True
        still_exiting = []
        for path, pid, start_ticks in exiting:
            field = 'stat'
            try:
                raw_stat = read((path / 'stat').read_text)
            except (FileNotFoundError, ProcessLookupError):
                try:
                    read(path.stat)
                except (FileNotFoundError, ProcessLookupError):
                    continue
                raise failure('The exiting owner process group could not be read.', pid, 'unreadable', start_ticks) from None
            except PermissionError:
                raise failure('The exiting owner process group could not be read.', pid, 'permission_denied', start_ticks) from None
            fields = raw_stat.rpartition(')')[2].split()
            if len(fields) < 20 or not raw_stat.startswith(f'{pid} (') or not re.fullmatch(r'[0-9]+', fields[19]):
                raise failure('Malformed /proc stat.', pid, 'malformed')
            if fields[19] != start_ticks:
                raise failure('An exiting owner process changed during inspection.', pid, 'identity_changed')
            field = 'threads'
            if not dead_group(path, pid, raw_stat, fields[19]):
                still_exiting.append((path, pid, start_ticks))
        exiting = still_exiting
    return entries


def _prove_session_absent(record: dict, *, proc: pathlib.Path = pathlib.Path('/proc'), require_pane=True,
                          launch_nonce=None, shell=None) -> bool:
    """Positive complete host census proving no live owner process holds this binding's session or handle."""
    from om_admin_fam_pod import LauncherScan
    from om_coordinator_launch import Refused, _identity

    handle = record.get('terminal')
    incarnation = record.get('incarnation')
    session = record.get('provider_session')
    boot = record.get('boot_id')
    route = _route(record.get('effective_route')) or _route(record.get('requested_route'))
    recorded_proc = record.get('provider_process')
    has_exact_pane = (isinstance(handle, str) and HANDLE.fullmatch(handle)
                      and isinstance(incarnation, str) and 0 < len(incarnation) <= 200)
    nonce = (ROLE_LAUNCH_NONCE + '=' + launch_nonce if route and route['agent'] == 'codex'
             and isinstance(launch_nonce, str) and NONCE_RE.fullmatch(launch_nonce) else None)
    session_only = (not require_pane and handle is None and incarnation is None
                    and route and (route['agent'] == 'claude' or nonce is not None))
    if (record.get('host') != 'local'
            or not isinstance(boot, str) or not UUID_RE.fullmatch(boot) or boot != st.boot_id()
            or not (has_exact_pane or session_only)
            or not isinstance(session, str) or not SESSION.fullmatch(session)
            or record.get('requested_provider_session') not in (None, session)
            or route is None or route['agent'] not in ('claude', 'codex')
            or (recorded_proc is not None and not _identity(recorded_proc))):
        return False
    budget = LauncherScan()
    try:
        if recorded_proc is not None:
            current = budget.call(_rebind_live_process, recorded_proc['pid'], proc=proc)
            if current is not None and current['start_ticks'] == recorded_proc['start_ticks']:
                return False
        entries = _scan_owner_processes(
            proc=proc, budget=budget, session=session,
            session_identities=_known_session_identities(record), handle=handle,
        )
        def surviving_shell(entry):
            return (_identity(shell) and all(entry['row'][key] == shell[key] for key in ('pid', 'start_ticks')))

        if any(entry['holds_session'] and runs_provider(entry['path'], in_argv=entry['session_in_argv'])
               or (entry['holds_handle'] and not surviving_shell(entry) and not _idle_claude_service(
                   entry['path'], entry['row'], session, proc=proc, budget=budget)) or
               (nonce is not None and nonce in entry.get('environ', ())) for entry in entries):
            return False
        if st.boot_id() != boot:
            return False
        if recorded_proc is not None:
            current = budget.call(_rebind_live_process, recorded_proc['pid'], proc=proc)
            if current is not None and current['start_ticks'] == recorded_proc['start_ticks']:
                return False
        return True
    except (OSError, ValueError, KeyError, TypeError, RecordError, RoleProblem, Refused, subprocess.TimeoutExpired):
        return False


def _earlier_boot(record) -> bool:
    saved, current = record.get('boot_id'), st.boot_id()
    return bool(UUID_RE.fullmatch(str(saved)) and UUID_RE.fullmatch(str(current)) and saved != current)


def _retire_stale_absence_proof(adapter, row: dict, binding: dict, shown: dict, *,
                                proc: pathlib.Path = pathlib.Path('/proc')) -> dict | None:
    """Prove retirement absence after an unverified close when Orca answers terminal_handle_stale."""
    if (not isinstance(shown, dict) or shown.get('ok') is not False or shown.get('outage') is True
            or shown.get('code') != 'terminal_handle_stale'):
        return None
    prior_boot = _earlier_boot(row)
    if prior_boot:  # The reboot ended the recorded process (#1304). Nothing may hold its session now.
        row = dict(row, boot_id=st.boot_id(), provider_process=None)
    if not _prove_session_absent(row, proc=proc):
        return None
    try:
        rows, observed_runtime = _rebind_inventory(adapter)
        if prior_boot:  # Orca can restore the tab under another handle.
            _role_workspace_empty(adapter, observed_runtime, row['worktree'])
    except RoleProblem:
        return None
    if binding['terminal'] in rows:
        return None
    if not _prove_session_absent(row, proc=proc):
        return None
    show_receipt = {'ok': False, 'code': 'terminal_handle_stale', 'outage': False}
    message = shown.get('message')
    if isinstance(message, str) and message.strip():
        show_receipt['message'] = message.strip()[:240]
    return {
        'kind': 'terminal_stale_absent',
        'binding': binding,
        'readback': {
            'terminal_show': show_receipt,
            'orca_runtime': observed_runtime,
            'inventory_absent': True,
            'boot_id': row['boot_id'],
            'session': row['provider_session'],
            'provider_absent': True,
        },
    }


def _valid_stale_absent_proof(proof: dict, record: dict, current_boot: str) -> bool:
    if proof.get('kind') != 'terminal_stale_absent':
        return False
    readback = proof.get('readback')
    show = readback.get('terminal_show') if isinstance(readback, dict) else None
    return (isinstance(readback, dict)
            and isinstance(show, dict)
            and show.get('ok') is False
            and show.get('outage') is not True
            and show.get('code') == 'terminal_handle_stale'
            and readback.get('inventory_absent') is True
            and readback.get('provider_absent') is True
            and isinstance(readback.get('orca_runtime'), str) and bool(readback['orca_runtime'])
            and readback.get('boot_id') == current_boot
            and readback.get('session') == record.get('provider_session')
            and isinstance(readback.get('session'), str) and SESSION.fullmatch(readback['session']) is not None)


def _valid_pending_close_exit(exit_proof, record: dict, runtime: str) -> bool:
    return (isinstance(exit_proof, dict)
            and exit_proof.get('kind') == 'terminal_close'
            and exit_proof.get('runtime') == runtime
            and exit_proof.get('runtime') == record.get('orca_runtime')
            and exit_proof.get('handle') == record.get('terminal')
            and isinstance(record.get('terminal'), str) and HANDLE.fullmatch(record['terminal']) is not None)


def _inspect_live_role_pane(adapter, runtime: str, pane: dict, record: dict, route: dict, *,
                            proc: pathlib.Path = pathlib.Path('/proc'), relaunch_caller=None) -> tuple[str, dict]:
    """Classify a connected exact role pane as live_provider, shell_only (with positive absence), or hold."""
    from om_admin_fam_pod import LauncherScan
    from om_coordinator_launch import Refused, _identity, codex_runtime_paths, process_arguments
    from om_orca_restart import MAX_ARGV

    if (not isinstance(pane, dict) or pane.get('orphaned') is not False
            or not isinstance(pane.get('tabId'), str) or not pane['tabId']
            or not isinstance(pane.get('leafId'), str) or not pane['leafId']):
        raise RoleProblem('held', 'role_pane_unverified', 'Orca did not prove the exact local role pane identity.')
    pane_key = pane['tabId'] + ':' + pane['leafId']
    if pane.get('paneKey') not in (None, pane_key):
        raise RoleProblem('held', 'role_pane_unverified', 'Orca reported a contradictory pane key for the recorded role pane.')
    boot = record.get('boot_id')
    session = record.get('provider_session')
    recorded_route = _route(record.get('effective_route')) or _route(record.get('requested_route'))
    recorded_proc = record.get('provider_process')
    if (record.get('host') != 'local'
            or not isinstance(boot, str) or not UUID_RE.fullmatch(boot) or boot != st.boot_id()
            or not isinstance(session, str) or not SESSION.fullmatch(session)
            or record.get('requested_provider_session') not in (None, session)
            or recorded_route is None or recorded_route['agent'] not in ('claude', 'codex')
            or (recorded_proc is not None and not _identity(recorded_proc))):
        raise RoleProblem('held', 'role_binding_unverified', 'The role lacks an exact retained local session and route binding.')

    budget = LauncherScan()
    read = budget.call
    try:
        service = read(orca_service_group_before, budget.deadline)
        if not service:
            raise RecordError('Orca service is unavailable.')
        _, control_group = service
        codex_exe = None
        if recorded_route['agent'] == 'codex':
            _, binary = read(codex_runtime_paths, agent_executable('codex'))
            cinfo = read(binary.stat)
            codex_exe = (cinfo.st_dev, cinfo.st_ino)
        else:
            with contextlib.suppress(OSError, ValueError, KeyError, Refused):
                _, binary = read(codex_runtime_paths, agent_executable('codex'))
                cinfo = read(binary.stat)
                codex_exe = (cinfo.st_dev, cinfo.st_ino)

        entries = _scan_owner_processes(
            proc=proc, budget=budget, session=session,
            session_identities=_known_session_identities(record), handle=pane['handle'],
        )

        pane_related = [entry for entry in entries if entry['holds_handle']]
        seen_pids = {entry['row']['pid'] for entry in pane_related}
        expanded = True
        while expanded:
            expanded = False
            pane_ttys = {entry['row']['tty'] for entry in pane_related if entry['row']['tty'] > 0}
            pane_sessions = {entry['row']['session'] for entry in pane_related if entry['row']['session'] > 0}
            for entry in entries:
                row = entry['row']
                if row['pid'] in seen_pids:
                    continue
                if ((row['tty'] > 0 and row['tty'] in pane_ttys)
                        or (row['session'] > 0 and row['session'] in pane_sessions)
                        or row['parent'] in seen_pids):
                    pane_related.append(entry)
                    seen_pids.add(row['pid'])
                    expanded = True

        def matches_agent_exe(entry: dict, agent: str, *, strict: bool) -> bool:
            if agent == 'claude':
                try:
                    pinned = read(provider_process, entry['row']['pid'], proc=proc)
                except RecordError as error:
                    if str(error) == 'The native provider executable is not an installed Claude version.':
                        return False
                    if not strict:
                        return False
                    raise
                except OSError:
                    if not strict:
                        return False
                    raise
                return pinned == {'pid': entry['row']['pid'], 'start_ticks': entry['row']['start_ticks']}
            if agent == 'codex':
                return codex_exe is not None and entry['exe_id'] == codex_exe
            return False

        recorded_agent = recorded_route['agent']
        foreground_providers = [
            entry for entry in pane_related
            if (entry['row']['group'] > 0 and entry['row']['tty'] > 0
                and entry['row']['group'] == entry['row']['foreground']
                and matches_agent_exe(entry, recorded_agent, strict=True))
        ]
        if foreground_providers:
            if len(foreground_providers) != 1:
                raise RoleProblem('held', 'role_pane_ambiguous', 'More than one live provider process occupies the recorded role pane.')
            prov = foreground_providers[0]
            prov_row = prov['row']
            prov_id = {'pid': prov_row['pid'], 'start_ticks': prov_row['start_ticks']}
            if (prov['handles'] != [pane['handle']] or prov['pane_keys'] != [pane_key]
                    or pane.get('agentIdentity') not in (None, '', recorded_agent)
                    or prov['cwd'] != pane['worktreePath']
                    or not read(in_orca_service, prov_row['pid'], control_group, proc=proc)):
                raise RoleProblem('held', 'role_provider_foreign', 'A foreign or unproved provider process occupies the recorded role pane.')
            scope = [word for word in prov['environ'] if word.startswith('OM_BROWSER_SCOPE=')]
            owner = [word for word in prov['environ'] if word.startswith('OM_OWNER_SESSION=')]
            if (scope != ['OM_BROWSER_SCOPE=' + role_browser_env(record['role'])['OM_BROWSER_SCOPE']]
                    or len(owner) > 1 or owner == ['OM_OWNER_SESSION=1']):
                raise RoleProblem('held', 'role_provider_unfenced',
                                  'An unfenced provider process is running in the recorded role pane without standing role browser scope.')
            argv = read(process_arguments, prov['path'])
            try:
                _rebind_provider_route(adapter, runtime, pane, argv, prov_id, record, route, resumed=False)
            except RoleProblem as problem:
                if problem.code in ('rebind_launch_unverified', 'rebind_session_unavailable'):
                    raise RoleProblem('held', 'role_provider_unfenced',
                                      'An unfenced or foreign provider invocation is running in the recorded role pane.') from None
                if problem.code == 'rebind_session_mismatch':
                    raise RoleProblem('held', 'role_provider_foreign',
                                      'A provider running a different session occupies the recorded role pane.') from None
                if relaunch_caller is not None:
                    raise RoleProblem('held', problem.code, 'Exit the running Director first.') from None
                raise
            if recorded_proc is not None and recorded_proc != prov_id:
                raise RoleProblem('held', 'role_provider_changed', 'A different provider process occupies the recorded role pane.')
            for entry in entries:
                if not entry['holds_session'] or entry['row']['pid'] == prov_row['pid']:
                    continue
                if (recorded_agent == 'codex' and entry['row']['pid'] == prov_row['parent']
                        and entry['handles'] == [pane['handle']] and entry['pane_keys'] == [pane_key]
                        and entry['row']['tty'] == prov_row['tty'] and entry['row']['session'] == prov_row['session']):
                    continue
                raise RoleProblem('held', 'role_session_live_elsewhere',
                                  'Another live process holds the recorded provider session elsewhere.')
            if (st.boot_id() != boot
                    or read(process_stat, prov_row['pid'], proc=proc, include_session=True) != prov_row
                    or read(process_arguments, prov['path']) != argv
                    or not read(in_orca_service, prov_row['pid'], control_group, proc=proc)
                    or read(orca_service_group_before, budget.deadline) != service):
                raise RecordError('The native provider or Orca process changed.')
            return 'live_provider', prov_id

        if not pane_related:
            raise RoleProblem('held', 'role_pane_unverified',
                              'Orca reports the recorded pane connected, but no exact shell or provider process was proved for it.')
        for entry in pane_related:
            if matches_agent_exe(entry, 'claude', strict=False) or matches_agent_exe(entry, 'codex', strict=False):
                raise RoleProblem('held', 'role_provider_unfenced',
                                  'A foreign or unfenced provider process is running in the recorded role pane.')
        if len(pane_related) != 1:
            raise RoleProblem('held', 'role_pane_occupied', 'Another live process occupies the recorded role pane.')
        only = pane_related[0]
        shell_row = only['row']
        children_path = only['path'] / 'task' / str(shell_row['pid']) / 'children'
        expected_children = []
        if relaunch_caller is not None:
            caller, sudo_child = relaunch_caller
            if shell_row != caller:
                raise RoleProblem('held', 'role_pane_occupied', 'The caller is not the role pane foreground shell.')
            expected_children = [str(sudo_child).encode()]

        def shell_children():
            return read(children_path.read_bytes)[:4097].split() if children_path.exists() else []

        if (only['handles'] != [pane['handle']] or only['pane_keys'] != [pane_key]
                or only['cwd'] != pane['worktreePath']
                or not read(in_orca_service, shell_row['pid'], control_group, proc=proc)
                or shell_row['tty'] <= 0
                or not (shell_row['group'] == shell_row['foreground'] == shell_row['pid'] == shell_row['session'])
                or shell_children() != expected_children
                or not read(_is_trusted_shell, only['path'],
                            read(_read_bounded_nul_words, only['path'] / 'cmdline', MAX_ARGV))):
            raise RoleProblem('held', 'role_pane_occupied', 'The recorded role pane is not a verified idle shell.')

        if recorded_proc is not None:
            prior = read(_rebind_live_process, recorded_proc['pid'], proc=proc)
            if prior is not None and prior['start_ticks'] == recorded_proc['start_ticks']:
                raise RoleProblem('held', 'role_session_live_elsewhere', 'The recorded provider process is still running.')
        if any(entry['holds_session'] for entry in entries):
            raise RoleProblem('held', 'role_session_live_elsewhere',
                              'A live process holds the recorded provider session elsewhere.')
        if (st.boot_id() != boot
                or not read(in_orca_service, shell_row['pid'], control_group, proc=proc)
                or read(orca_service_group_before, budget.deadline) != service
                or read(process_stat, shell_row['pid'], proc=proc, include_session=True) != shell_row
                or shell_children() != expected_children):
            raise RecordError('The shell or Orca process changed during verification.')
        if recorded_proc is not None:
            prior = read(_rebind_live_process, recorded_proc['pid'], proc=proc)
            if prior is not None and prior['start_ticks'] == recorded_proc['start_ticks']:
                raise RoleProblem('held', 'role_session_live_elsewhere', 'The recorded provider process is still running.')
        return 'shell_only', {'pid': shell_row['pid'], 'start_ticks': shell_row['start_ticks']}
    except RoleProblem:
        raise
    except (OSError, ValueError, KeyError, TypeError, RecordError, Refused, subprocess.TimeoutExpired):
        raise RoleProblem('held', 'provider_process_unverified',
                          'The native provider process evidence is unavailable or changed.') from None


def _retire_terminal_state(adapter, row: dict) -> tuple[str, dict]:
    """Read one exact terminal, distinguishing an exit from a missing handle."""
    handle = row.get('terminal')
    if not isinstance(handle, str) or not HANDLE.fullmatch(handle):
        return 'unknown', {}
    try:
        reply = adapter.orca('terminal', 'show', '--terminal', handle)
    except (OSError, subprocess.TimeoutExpired):
        return 'unknown', {}
    if not isinstance(reply, dict):
        return 'unknown', {}
    if reply.get('ok') is False and reply.get('outage') is not True and reply.get('code') in (
            'terminal_handle_stale', 'terminal_not_found', 'terminal_gone'):
        return 'absent', reply
    result = reply.get('result') if reply.get('ok') is True else None
    term = result.get('terminal') if isinstance(result, dict) else None
    if not _exact_role_pane(term, row):
        return 'unknown', reply
    if term.get('connected') is True:
        return 'live', reply
    if _terminal_exit_kind(term):
        return 'exited', reply
    return 'unknown', reply


def _terminal_exit_kind(pane):
    cause = pane.get('exitCause')
    if pane.get('connected') is False and isinstance(cause, dict) and cause.get('kind') in (
            'exited', 'signal', 'signaled', 'killed'):
        return cause['kind']
    return None


def _exact_role_exit(pane, record):
    return _exact_role_pane(pane, record) and _terminal_exit_kind(pane)


def _role_tabs(adapter, runtime, worktree):
    from om_admin_fam_pod import terminal_topology

    groups = {}
    rows, tabs, _ = terminal_topology(adapter, by_worktree=groups, runtime=runtime)
    if tabs is None:
        raise _rebind_hold('topology_unverified', 'Orca did not prove the role workspace tab layout.')
    return [row for row in rows if row['worktree'] == worktree], groups.get(worktree, set())


def _only_listed_role_tab(adapter, runtime, pane):
    rows, tabs = _role_tabs(adapter, runtime, pane['worktreePath'])
    return (len(rows) == 1 and tabs == {pane['tabId']} and rows[0]['connected']
            and (rows[0]['handle'], rows[0]['incarnation_id'], rows[0]['tab'], rows[0]['leaf'])
            == (pane['handle'], pane['incarnationId'], pane['tabId'], pane['leafId']))


def _relaunch_caller(proc=pathlib.Path('/proc')):
    """Prove the owner shell and the exact sudo chain waiting in its command substitution."""
    from om_orca_restart import MAX_ARGV

    refusal = _rebind_hold('caller_unverified', 'Run the relaunch command substitution from the idle Director shell.')
    try:
        output = os.fstat(sys.stdout.fileno())
        if os.geteuid() != 0 or not stat.S_ISFIFO(output.st_mode):
            raise refusal
        owner_uid = c.uidgid()[0]
        sudo_exe = pathlib.Path('/usr/bin/sudo').stat()
        if sudo_exe.st_uid != 0 or sudo_exe.st_mode & 0o022:
            raise refusal
        child = process_stat(os.getpid(), proc=proc, include_session=True)
        sudo_child = None
        for _ in range(4):
            parent = process_stat(child['parent'], proc=proc, include_session=True)
            path = proc / str(parent['pid'])
            children = path / 'task' / str(parent['pid']) / 'children'
            if _read_bounded_nul_words(children, 4096)[0].split() != [str(child['pid'])]:
                raise refusal
            if parent['uid'] == owner_uid:
                if (sudo_child != child['pid'] or parent['tty'] <= 0
                        or not parent['pid'] == parent['group'] == parent['session'] == parent['foreground']
                        or (child['group'], child['session'], child['tty'])
                        != (parent['group'], parent['session'], parent['tty'])
                        or not _is_trusted_shell(path, _read_bounded_nul_words(path / 'cmdline', MAX_ARGV))):
                    raise refusal
                for index, fd in enumerate((path / 'fd').iterdir()):
                    if index >= _MAX_SCAN_FDS:
                        raise refusal
                    info = fd.stat()
                    if (info.st_dev, info.st_ino) != (output.st_dev, output.st_ino):
                        continue
                    fdinfo = (path / 'fdinfo' / fd.name).read_text().splitlines()
                    if any(line.startswith('flags:')
                           and int(line.split()[1], 8) & (os.O_ACCMODE | os.O_PATH) == os.O_RDONLY
                           for line in fdinfo):
                        return parent, sudo_child
                raise refusal
            exe = (path / 'exe').stat()
            if parent['uid'] != 0 or (exe.st_dev, exe.st_ino) != (sudo_exe.st_dev, sudo_exe.st_ino):
                raise refusal
            sudo_child, child = parent['pid'], parent
    except (OSError, ValueError, IndexError, RecordError):
        raise refusal from None
    raise refusal


def _director_relaunch_command(records, adapter, *, proc=pathlib.Path('/proc')):
    """Prepare the fenced exec in the owner's local shell using process evidence."""
    from om_orca_restart import MAX_ENV

    caller = _relaunch_caller(proc)
    place = placement('director')
    project = place['project']
    record = records.get('director', project, strict=True)
    if problem := _director_branch_problem('director', place, record):
        raise RoleProblem('held', *problem)
    if (not settled_standing_role(record) or record['state'] != 'running'
            or record['effective_route']['agent'] != 'claude' or record['boot_id'] != st.boot_id()):
        raise _rebind_hold('record_unverified', 'The Director has no settled retained Claude binding on this boot.')
    path = proc / str(caller[0]['pid'])
    try:
        cwd = os.readlink(path / 'cwd')
        env = _read_bounded_nul_words(path / 'environ', MAX_ENV)
        children = (path / 'task' / path.name / 'children').read_bytes()[:4097].split()
    except (OSError, ValueError):
        raise _rebind_hold('caller_unverified', 'The Director shell worktree or environment could not be read.') from None
    handles = [word.partition('=')[2] for word in env if word.startswith('ORCA_TERMINAL_HANDLE=')]
    keys = [word.partition('=')[2] for word in env if word.startswith('ORCA_PANE_KEY=')]
    if cwd != place['worktree'] or len(handles) != 1 or not HANDLE.fullmatch(handles[0]):
        raise _rebind_hold('caller_unverified', 'Run the relaunch in the idle Director tab and worktree.')
    if children != [str(caller[1]).encode()]:
        raise RoleProblem('held', 'role_pane_occupied', 'Another process is using the Director shell.')
    route, session = record['effective_route'], record['provider_session']
    if not _retained_session_file(session, place, route):
        raise _rebind_hold('session_unavailable', 'The retained Director session file is unavailable.')
    if standing_role_process(record, tty=caller[0]['tty'], proc=proc) is not None:
        raise _rebind_hold('pane_occupied', 'Exit the running Director first.')

    handle = handles[0]
    pane_key = keys[0] if len(keys) == 1 and keys[0] else None
    shown = _local_role_call(adapter, 'terminal', 'show', '--terminal', handle)
    pane = _native_field(shown, 'terminal')
    run_reply = _local_role_call(adapter, 'orchestration', 'run-show', '--id', record['run'])
    run = _native_field(run_reply, 'run')
    run = run if isinstance(run, dict) else {}
    role_layout_warnings(record, {'handle': handle, 'pane_key': pane_key},
                         pane if isinstance(pane, dict) else None, run.get('coordinator_handle'),
                         generation=run.get('consumer_generation'), run_pane_key=run.get('coordinator_pane_key'))
    if (records.get('director', project, strict=True) != record or _relaunch_caller(proc) != caller
            or standing_role_process(record, tty=caller[0]['tty'], proc=proc) is not None):
        raise _rebind_hold('binding_changed', 'The role or invoking shell changed during relaunch checks.')

    draft = _role_launch_record('bring-back', record, place, route, session, record['status_nonce'])
    environment = {'ORCA_TERMINAL_HANDLE': handle}
    if pane_key:
        environment['ORCA_PANE_KEY'] = pane_key
    return 'exec ' + _role_launch_command(draft, environment=environment, remove_env=('OM_OWNER_SESSION',))


def _adoption_caller(proc):
    """Read the invoking tab from the local sudo ancestry, without asking Orca about its layout."""
    from om_orca_restart import MAX_ENV

    owner_uid = c.uidgid()[0]
    refusal = RoleProblem('held', 'caller_unverified', 'Run this with your own sudo inside the role tab.')
    if (os.geteuid() != 0 or os.environ.get('SUDO_UID') != str(owner_uid)
            or not os.isatty(0) or not os.isatty(1)):
        raise refusal
    try:
        sudo = pathlib.Path('/usr/bin/sudo').stat()
        parent = process_stat(os.getppid(), proc=proc, include_session=True)
        saw_sudo = False
        for _ in range(4):
            if parent['uid'] != 0:
                break
            binary = (proc / str(parent['pid']) / 'exe').stat()
            if (binary.st_dev, binary.st_ino) != (sudo.st_dev, sudo.st_ino):
                raise refusal
            saw_sudo = True
            parent = process_stat(parent['parent'], proc=proc, include_session=True)
        service = orca_service_group_before(time.monotonic() + 2)
        if not (saw_sudo and parent['uid'] == owner_uid and parent['tty'] > 0
                and service is not None and in_orca_service(parent['pid'], service[1], proc=proc)):
            raise refusal
        env = dict(word.split('=', 1) for word in _read_bounded_nul_words(
            proc / str(parent['pid']) / 'environ', MAX_ENV) if '=' in word)
        if not HANDLE.fullmatch(env.get('ORCA_TERMINAL_HANDLE', '')):
            raise refusal
        if (orca_service_group_before(time.monotonic() + 2) != service
                or not in_orca_service(parent['pid'], service[1], proc=proc)):
            raise refusal
        return parent, env
    except (OSError, ValueError, RecordError, subprocess.TimeoutExpired):
        raise refusal from None


def _verified_process_lineage(process, ancestor, *, budget, proc):
    """Confirm ancestry between the same live process instances seen by the census."""
    pid, parent = process['pid'], ancestor['pid']
    before = budget.call(_rebind_live_process, pid, proc=proc)
    if before is None or before['start_ticks'] != process['start_ticks']:
        return False
    if not budget.call(descendant, pid, parent, proc=proc):
        return False
    anchor = budget.call(_rebind_live_process, parent, proc=proc)
    return (anchor is not None and anchor['start_ticks'] == ancestor['start_ticks']
            and budget.call(_rebind_live_process, pid, proc=proc) == before)


def _installer_lineage(process, installer_process, *, budget, proc):
    return installer_process is not None and (
        _verified_process_lineage(process, installer_process, budget=budget, proc=proc)
        or _verified_process_lineage(installer_process, process, budget=budget, proc=proc))


def _installer_identity(value):
    from om_coordinator_launch import _identity
    from om_owner_requests import valid_output_pipe

    if isinstance(value, dict) and 'output_pipe' in value:
        return (valid_output_pipe(value['output_pipe'])
                and _identity({key: field for key, field in value.items() if key != 'output_pipe'}))
    return _identity(value)


def _process_executable_id(path, read):
    info = read((path / 'exe').stat)
    return info.st_dev, info.st_ino


def _claude_ugrep_argv0(path):
    # The bundled executable dispatches this exact argv[0] to ugrep.
    with (path / 'cmdline').open('rb') as stream:
        return stream.read(6) == b'ugrep\0'


def _claude_ugrep_arguments(argv):
    # The generated shell functions vary. Parse only options that take
    # no separate value, leaving exactly one pattern and no file operands.
    if not 3 <= len(argv) <= 32 or argv[0] != 'ugrep' or argv[-1].startswith('-'):
        return False
    options = argv[1:-1]
    if options[-1] == '--':
        options = options[:-1]
    return (any(option in ('-E', '--extended-regexp') for option in options)
            and all(option in ('-E', '--extended-regexp', '-G', '-I', '--ignore-binary', '--ignore-files', '--hidden',
                               '--encoding=UTF-8', '--line-buffered', '--no-config', '--no-color')
                    or re.fullmatch(r'--colou?r(?:=(?:auto|always|never))?', option, re.ASCII)
                    or re.fullmatch(r'--exclude-dir=[.A-Za-z0-9_*-]{1,80}', option, re.ASCII)
                    for option in options))


def _installed_stdin_filter(entry, read, claude_exe=None):
    from om_orca_restart import MAX_ENV

    # Establish the executable before doing an extra argv read. Accept only
    # filter forms that use stdin and have no file operand.
    if entry['holds_transcript']:
        return None
    path = entry['path']
    identity = _process_executable_id(path, read)
    if entry['exe_id'] is not None and identity != entry['exe_id']:
        raise _standing_session_conflict(entry, 'role_session_live_elsewhere')
    if identity == claude_exe:
        argv = read(_read_bounded_nul_words, path / 'cmdline', MAX_ENV)
        return ('ugrep', identity) if _claude_ugrep_arguments(argv) else None
    for name in ('grep', 'cut'):
        binary = read(pathlib.Path('/usr/bin', name).stat)
        if (binary.st_dev, binary.st_ino) != identity:
            continue
        argv = read(_read_bounded_nul_words, path / 'cmdline', MAX_ENV)
        if name == 'grep' and len(argv) == 3 and argv[1] == '-E' and not argv[2].startswith('-'):
            return name, identity
        if name == 'cut' and len(argv) == 2 and re.fullmatch(r'-c[0-9,-]+', argv[1]):
            return name, identity
    return None


def _installer_output_filter(entry, entries, installer, provider, *, budget, proc, transcript, claude_exe=None):
    """Prove an installed stdin-only filter consumes this installer's output."""
    from om_owner_requests import output_pipe_identity

    if installer is None or 'output_pipe' not in installer or provider is None:
        return False
    read = budget.call
    helper, path = entry['row'], entry['path']
    try:
        filter_pin = _installed_stdin_filter(entry, read, claude_exe)
        if filter_pin is None:
            return False
        name, executable_id = filter_pin
        pipe_in = read(output_pipe_identity, path / 'fd/0', writable=False)
        if pipe_in is None:
            return False
        by_pid = {candidate['row']['pid']: candidate for candidate in entries}

        def possible_shells(candidate, allow_wrappers):
            parent = candidate['row']['parent']
            parents = {parent: ()}
            wrappers = ()
            for _ in range(2 if allow_wrappers else 0):
                wrapper = by_pid.get(parent)
                if wrapper is None or wrapper['row']['parent'] in parents:
                    break
                wrappers += (wrapper,)
                parent = wrapper['row']['parent']
                parents[parent] = wrappers
            return parents

        parents = possible_shells(entry, name == 'ugrep')
        job = []
        pid = installer['pid']
        for _ in range(64):
            row = read(process_stat, pid, proc=proc, include_session=True)
            if not job and row['start_ticks'] != installer['start_ticks']:
                return False
            job.append(row)
            if row['parent'] in parents:
                break
            if row['parent'] <= 1:
                return False
            pid = row['parent']
        else:
            return False
        branch = job[-1]
        shell_pid = branch['parent']
        job_fields = ('group', 'session', 'tty')
        job_key = tuple(branch[key] for key in job_fields)
        if branch['pid'] == helper['pid'] or tuple(helper[key] for key in job_fields) != job_key:
            return False
        shell = read(process_stat, shell_pid, proc=proc, include_session=True)
        if shell['uid'] != helper['uid'] or not _verified_process_lineage(
                shell, provider, budget=budget, proc=proc):
            return False
        shell_path = proc / str(shell_pid)
        shell_exe = _process_executable_id(shell_path, read)
        for shell_name in ('sh', 'bash', 'zsh'):
            try:
                installed = read(pathlib.Path('/usr/bin', shell_name).stat)
            except FileNotFoundError:
                continue
            if (installed.st_dev, installed.st_ino) == shell_exe:
                break
        else:
            return False

        def pipe_endpoints(process_path):
            return (read(output_pipe_identity, process_path / 'fd/0', writable=False),
                    read(output_pipe_identity, process_path / 'fd/1', writable=True))

        def prove_wrapper(child, wrapper, endpoints):
            # Only the owning shell's fork with the one verified live applet
            # and both matching endpoints is a transparent pipeline stage.
            row, wrapper_path = wrapper['row'], wrapper['path']
            child = child['row']
            if (shell_name != 'zsh' or row['uid'] != child['uid']
                    or tuple(row[key] for key in job_fields) != job_key
                    or _process_executable_id(wrapper_path, read) != shell_exe):
                return False
            children = wrapper_path / 'task' / str(row['pid']) / 'children'
            listed = read(_read_bounded_nul_words, children, 4096, allow_empty=True)
            if len(listed) != 1 or listed[0].split() != [str(child['pid'])]:
                return False
            if transcript(wrapper):
                raise _standing_session_conflict(wrapper, 'role_session_live_elsewhere')
            if pipe_endpoints(wrapper_path) != endpoints:
                return False
            stable = (read(process_stat, row['pid'], proc=proc, include_session=True) == row
                      and read(_read_bounded_nul_words, children, 4096, allow_empty=True) == listed)
            if _process_executable_id(wrapper_path, read) != shell_exe:
                raise _standing_session_conflict(wrapper, 'role_session_live_elsewhere')
            return stable

        def prove_wrappers(applet, wrappers, endpoints):
            # Pin one pair for the entire chain. Adjacent comparisons can
            # accept a wrapper that changes pipes between the two reads.
            if None in endpoints or pipe_endpoints(applet['path']) != endpoints:
                return False
            if not all(prove_wrapper(child, wrapper, endpoints)
                       for child, wrapper in zip((applet, *wrappers), wrappers)):
                return False
            for wrapper in wrappers:
                if pipe_endpoints(wrapper['path']) != endpoints:
                    return False
                if _process_executable_id(wrapper['path'], read) != shell_exe:
                    raise _standing_session_conflict(wrapper, 'role_session_live_elsewhere')
            return pipe_endpoints(applet['path']) == endpoints

        wrappers = parents[shell_pid]
        # A direct filter may write to the terminal. A wrapper, or a filter
        # proved as cut's upstream, must retain both directional pipes.
        applet_endpoints = ((pipe_in, read(output_pipe_identity, path / 'fd/1', writable=True))
                            if wrappers else None)
        if applet_endpoints is not None and not prove_wrappers(entry, wrappers, applet_endpoints):
            return False
        upstream_endpoints = (installer['output_pipe'], pipe_in)
        upstream = upstream_pin = upstream_wrappers = None
        if pipe_in != installer['output_pipe']:
            if name != 'cut':
                return False
            # The reported pipeline has one intermediate grep. Require it to
            # connect both real pipes and belong to the same shell job.
            for candidate in entries:
                row = candidate['row']
                if row['uid'] != helper['uid'] or tuple(row[key] for key in job_fields) != job_key:
                    continue
                if row['pid'] in (helper['pid'], branch['pid']):
                    continue
                candidate_wrappers = possible_shells(candidate, True).get(shell_pid)
                if candidate_wrappers is None:
                    continue
                try:
                    proof = _installed_stdin_filter(candidate, read, claude_exe)
                    connected = (proof is not None and proof[0] in ('grep', 'ugrep')
                                 and (not candidate_wrappers or proof[0] == 'ugrep')
                                 and prove_wrappers(candidate, candidate_wrappers, upstream_endpoints))
                except (FileNotFoundError, ProcessLookupError):
                    continue
                if connected:
                    upstream = candidate
                    upstream_pin = proof
                    upstream_wrappers = candidate_wrappers
                    job.append(row)
                    break
            else:
                return False
        if _installed_stdin_filter(entry, read, claude_exe) != filter_pin or transcript(entry):
            raise _standing_session_conflict(entry, 'role_session_live_elsewhere')
        if upstream is not None:
            if _installed_stdin_filter(upstream, read, claude_exe) != upstream_pin or transcript(upstream):
                raise _standing_session_conflict(upstream, 'role_session_live_elsewhere')
            upstream_path = upstream['path']
            connected = prove_wrappers(upstream, upstream_wrappers, upstream_endpoints)
            if _process_executable_id(upstream_path, read) != upstream_pin[1]:
                raise _standing_session_conflict(upstream, 'role_session_live_elsewhere')
            if not connected:
                return False
        connected = (read(output_pipe_identity, path / 'fd/0', writable=False) == pipe_in
                     and (applet_endpoints is None or prove_wrappers(entry, wrappers, applet_endpoints)))
        if _process_executable_id(path, read) != executable_id:
            raise _standing_session_conflict(entry, 'role_session_live_elsewhere')
        return (connected
                and _process_executable_id(shell_path, read) == shell_exe
                and all(read(process_stat, row['pid'], proc=proc, include_session=True) == row
                        for row in [*job, shell, helper]))
    except (FileNotFoundError, ProcessLookupError):
        return False
    except RecordError as error:
        if str(error) == 'Process exited':
            return False
        raise


_STANDING_EXECUTABLES = r'(?:claude|codex|zsh|bash|sh|node|python3(?:[.]\d{1,2})?|sudo|omctl|orca|other)'
STANDING_CONFLICT = re.compile(r'pid=[1-9]\d{0,9} exe=' + _STANDING_EXECUTABLES, re.ASCII)


def standing_refusal_detail(code, detail):
    pattern = STANDING_CENSUS_DETAIL if code == 'rebind_process_unverified' else STANDING_CONFLICT
    return detail if isinstance(detail, str) and pattern.fullmatch(detail) else None


def _standing_session_conflict(entry, code):
    executable = 'other'
    with contextlib.suppress(OSError):
        name = pathlib.Path(os.readlink(entry['path'] / 'exe')).name
        if re.fullmatch(_STANDING_EXECUTABLES, name, re.ASCII):
            executable = name
    return RoleProblem('held', code, 'Another live process holds this role or its session.',
                       conflict=f"pid={entry['row']['pid']} exe={executable}")


def _standing_path_reference(entry, session, *, budget):
    """Allow a session directory or an exact transcript filename at the end of an argument."""
    from om_orca_restart import MAX_ENV

    try:
        words = budget.call(_read_bounded_nul_words, entry['path'] / 'cmdline', MAX_ENV)
        executable = budget.call((entry['path'] / 'exe').stat)
    except (FileNotFoundError, ProcessLookupError):
        return False
    if (executable.st_dev, executable.st_ino) != entry['exe_id']:
        raise RecordError('A session helper changed executables during verification.')
    basename = session + '.jsonl'
    session = session.lower()
    path_component = re.compile(r'(?<=/)(?i:' + re.escape(session) + r')(?=/|\.jsonl\Z)', re.ASCII)
    # The helper may have changed its arguments since the census found this session.
    found = False
    for word in words:
        if session not in word.lower():
            continue
        if word != basename and session in path_component.sub('', word).lower():
            return False
        found = True
    return found


def _standing_pty_sessions(record, *, budget):
    """Read Orca's local PTY roots within the standing census deadline."""
    from om_admin_fam_pod import Native as PodNative
    from om_orca_names import orca

    command = ('diagnostics', 'memory')
    if os.geteuid() == c.uidgid()[0]:
        worktrees = budget.call(orca, *command, local=True, timeout=budget.remaining()).get('worktrees')
    else:
        native = PodNative(record['project'])
        reply = budget.call(native.orca, *command, '--environment', 'local',
                            deadline=budget.deadline, bounded_read=True)
        worktrees = _native_field(reply, 'worktrees')
    if not isinstance(worktrees, list):
        return []
    matches = [row.get('sessions') for row in worktrees if isinstance(row, dict)
               and str(row.get('worktreeId')).partition('::')[2] == record['worktree']]
    return matches[0] if len(matches) == 1 and isinstance(matches[0], list) else []


def _independent_codex_tab(entry, lead, record, session_identities, sessions, *, budget, proc):
    from om_orca_restart import MAX_ENV

    if lead is None:
        return False
    row, lead_row = entry['row'], lead['row']
    if (row['tty'] <= 0 or row['tty'] == lead_row['tty'] or row['session'] == lead_row['session']
            or any(word.startswith(ROLE_LAUNCH_NONCE + '=') or word == 'OM_BROWSER_ROLE=Lead'
                   for word in entry['environ'])):
        return False
    for field, recorded in (('handles', 'terminal'), ('pane_keys', 'pane_key')):
        keys, lead_keys = entry[field], lead[field]
        if (len(keys) != 1 or not keys[0] or len(lead_keys) != 1 or not lead_keys[0]
                or keys[0] in (lead_keys[0], record.get(recorded))):
            return False
    if not HANDLE.fullmatch(entry['handles'][0]) or not HANDLE.fullmatch(lead['handles'][0]):
        return False

    # Bind the inherited pane key to Orca's PTY root and the live kernel session.
    panes = [pane for pane in sessions if isinstance(pane, dict)
             and (pane.get('paneKey') == entry['pane_keys'][0] or pane.get('pid') == row['session'])]
    if len(panes) != 1 or (panes[0].get('paneKey'), panes[0].get('pid')) != (entry['pane_keys'][0], row['session']):
        return False
    root = budget.call(process_stat, row['session'], proc=proc, include_session=True)
    if (root['uid'] != row['uid'] or root['tty'] != row['tty'] or root['session'] != root['pid']
            or not _verified_process_lineage(row, root, budget=budget, proc=proc)):
        return False

    # Recheck the independent tab after identifying the standing provider.
    read, path = budget.call, entry['path']
    session = record['provider_session'].lower()
    return (_process_executable_id(path, read) == entry['exe_id']
            and not _cmdline_holds_session(path / 'cmdline', session.encode('ascii'), budget=budget)
            and not any(_session_descriptor_claim(path, session, session_identities, budget=budget,
                                                  check_transcript=True))
            and read(_read_bounded_nul_words, path / 'environ', MAX_ENV, allow_empty=True) == entry['environ']
            and _process_executable_id(path, read) == entry['exe_id']
            and read(process_stat, row['pid'], proc=proc, include_session=True) == row)


_STANDING_CENSUS_RETRIES = 3


def _standing_census_retry_limit(error, *, is_owner: bool, exiting_slept: bool) -> int:
    """Return the bounded sleep cap for a transient standing-census failure, or 0 for deterministic failures."""
    if isinstance(error, (RoleProblem, subprocess.TimeoutExpired)):
        return 0
    census = getattr(error, 'census', None)
    if isinstance(census, str) and census.endswith((' cause=malformed', ' cause=identity_changed', ' cause=timeout')):
        return 0
    is_permission = (isinstance(error, PermissionError)
                     or isinstance(getattr(error, '__context__', None), PermissionError))
    if is_permission or (isinstance(census, str) and census.endswith(' cause=permission_denied')):
        return _STANDING_CENSUS_RETRIES if is_owner else 0
    if isinstance(census, str):
        if census.endswith(' cause=unreadable') and exiting_slept and ' field=stat ' in census:
            return 0
        return _STANDING_CENSUS_RETRIES
    if isinstance(error, RecordError) and str(error) in (
        'Malformed recorded process.',
        'Malformed installer process proof.',
        'The provider process inventory is unavailable.',
        'The installed Claude version is not an owner-owned regular file.',
    ):
        return 0
    if isinstance(error, (FileNotFoundError, ProcessLookupError, RecordError)):
        return _STANDING_CENSUS_RETRIES
    return 0


def standing_role_process(record, *, tty=None, proc=pathlib.Path('/proc'), deadline=None, user_manager=None,
                          ssh_sessions=None, installer_process=None, scan_seconds=None):
    """Prove the sole fenced standing-role process by its live process and session."""
    from om_admin_fam_pod import LauncherScan
    from om_coordinator_launch import Refused, _identity, codex_runtime_paths, process_arguments
    from om_orca_restart import MAX_ENV

    if scan_seconds is None:
        budget = LauncherScan()
    else:
        if type(scan_seconds) not in (int, float) or not 0.001 <= scan_seconds <= 30:
            raise ValueError('A standing-role scan needs a finite 0.001..30 second budget.')
        budget = LauncherScan(seconds=scan_seconds)
    if deadline is not None:
        budget.deadline = min(deadline, budget.deadline)
    route = record['effective_route']
    recorded_previous = record.get('provider_process')
    try:
        if recorded_previous is not None and not _identity(recorded_previous):
            raise RecordError('Malformed recorded process.')
        if installer_process is not None and not _installer_identity(installer_process):
            raise RecordError('Malformed installer process proof.')
        claude_installer_pipe = (route['agent'] == 'claude' and installer_process is not None
                                 and 'output_pipe' in installer_process)
        codex_exe = None
        codex_launcher = None
        try:
            codex_launcher, binary = codex_runtime_paths(agent_executable('codex'))
            info = binary.stat()
            codex_exe = info.st_dev, info.st_ino
        except (OSError, Refused):
            if route['agent'] == 'codex':
                raise
        provider_session = record['provider_session']
        session_identities = _known_session_identities(record)
        is_owner = os.geteuid() == c.uidgid()[0]
        seat_words = {name + '=' + record[key] for name, key in (
            ('ORCA_TERMINAL_HANDLE', 'terminal'), ('ORCA_PANE_KEY', 'pane_key')) if record.get(key)}

        def transcript(entry):
            return _session_descriptor_claim(entry['path'], provider_session.lower(), session_identities,
                                             budget=budget, check_transcript=True)[1]

        def observe_once(attempt, scan_state):
            observed = None
            observed_row = None
            observed_entry = None
            installer_claude_exe = None
            session_helpers = []
            codex_tabs = []
            bundled_helpers = set()
            previous = recorded_previous if record.get('boot_id') == st.boot_id() else None
            if previous:
                prior = budget.call(_rebind_live_process, previous['pid'], proc=proc)
                if prior is None or prior['start_ticks'] != previous['start_ticks']:
                    previous = None
            entries = _scan_owner_processes(
                proc=proc, budget=budget, session=provider_session, session_identities=session_identities,
                worktree=record['worktree'], recorded_pid=previous['pid'] if previous else None,
                user_manager=user_manager, ssh_sessions=ssh_sessions, installer_process=installer_process,
                allow_argv_sleep=attempt == 0, scan_state=scan_state, seat_words=seat_words,
            )
            for entry in entries:
                if entry['exe_id'] is None:
                    continue
                row = entry['row']
                process = {'pid': row['pid'], 'start_ticks': row['start_ticks']}
                claude = False
                if entry['cwd'] == record['worktree'] or entry['holds_session']:
                    try:
                        candidate = budget.call(provider_process, row['pid'], proc=proc)
                    except (FileNotFoundError, ProcessLookupError):
                        candidate = None
                    except RecordError as problem:
                        if str(problem) == 'Process exited':
                            candidate = None
                        elif str(problem) == 'The native provider executable is not an installed Claude version.':
                            candidate = False
                        else:
                            raise
                    if candidate is None:
                        _verify_census_exit(row['pid'], row['start_ticks'], proc=proc, budget=budget)
                        continue
                    claude = candidate == process
                    if (claude and process != previous and not entry['holds_session']
                            and _idle_claude_service(entry['path'], row, provider_session, proc=proc, budget=budget)):
                        continue
                codex = codex_exe is not None and entry['exe_id'] == codex_exe
                if claude and installer_process is None and process != previous and row['tty'] == 0:
                    try:
                        applet = budget.call(_claude_ugrep_argv0, entry['path'])
                    except (FileNotFoundError, ProcessLookupError):
                        _verify_census_exit(row['pid'], row['start_ticks'], proc=proc, budget=budget)
                        continue
                    if applet:
                        bundled_helpers.add(row['pid'])
                        session_helpers.append(entry)
                        continue
                if claude and claude_installer_pipe and process != previous:
                    try:
                        ugrep = _claude_ugrep_arguments(budget.call(
                            _read_bounded_nul_words, entry['path'] / 'cmdline', MAX_ENV))
                    except (FileNotFoundError, ProcessLookupError):
                        _verify_census_exit(row['pid'], row['start_ticks'], proc=proc, budget=budget)
                        continue
                    if ugrep:
                        # Applets share the Claude executable. Defer to the pipe
                        # proof, and refuse if it cannot pin this exact applet.
                        bundled_helpers.add(row['pid'])
                        session_helpers.append(entry)
                        continue
                if entry['holds_session'] and not codex and not claude and process != previous:
                    session_helpers.append(entry)
                    continue
                provider = claude if route['agent'] == 'claude' else codex
                if (record['role'] == 'lead' and route['agent'] == 'claude' and codex and not claude
                        and entry['cwd'] == record['worktree'] and not entry['holds_session'] and process != previous):
                    codex_tabs.append(entry)
                    continue
                if not (entry['holds_session'] or process == previous or
                        ((claude or codex) and entry['cwd'] == record['worktree'])):
                    continue
                if observed is not None:
                    raise _standing_session_conflict(entry, 'role_process_duplicate')
                if (previous is not None and process != previous and provider and entry['holds_session']
                        and entry['cwd'] == record['worktree'] and row['tty'] > 0):
                    raise _standing_session_conflict(entry, 'role_process_duplicate')
                if (not provider or entry['cwd'] != record['worktree'] or row['tty'] <= 0
                        or (tty is not None and row['tty'] != tty) or (previous is not None and process != previous)):
                    raise _standing_session_conflict(entry, 'role_session_live_elsewhere')
                argv = budget.call(process_arguments, entry['path'])
                role_target = 'director' if record['role'] == 'director' else 'lead ' + record['project']
                unfenced = _rebind_hold('launch_unverified', 'Exit the unfenced provider normally, then run '
                                        f'sudo omctl tasks roles {role_target} adopt-this-tab in that tab.')
                if ([word for word in entry['environ'] if word.startswith('OM_BROWSER_SCOPE=')]
                        != ['OM_BROWSER_SCOPE=' + role_browser_env(record['role'])['OM_BROWSER_SCOPE']]
                        or 'OM_OWNER_SESSION=1' in entry['environ']):
                    raise unfenced
                if route['agent'] == 'claude':
                    from om_orca_restart import claude_inline_settings

                    try:
                        observed_session, options = _rebind_invocation(record['role'], 'claude', argv)
                    except RoleProblem:
                        raise unfenced from None
                    if observed_session != record['provider_session']:
                        raise _rebind_hold('session_mismatch', 'Another provider session is running in the role worktree.')
                    settings = claude_inline_settings(options)
                    expected = statusline_settings(record)['statusLine']
                    if (options.get('--model'), options.get('--effort')) != (route['model'], route['effort']):
                        raise _rebind_hold('route_mismatch', 'The live provider differs from the retained role route.')
                    if not isinstance(settings, dict) or not statusline_matches(settings.get('statusLine'), expected):
                        raise unfenced
                else:
                    expected_args = provider_argv(record)[1:]
                    flags = role_mcp_flags(record['role'], 'codex')
                    prefix = expected_args[:-len(flags)] if flags else expected_args
                    accepted_args = [[*prefix, *variant] for variant in _accepted_role_mcp_flags(record['role'], 'codex')]
                    codex_nonce = [word for word in entry['environ'] if word.startswith(ROLE_LAUNCH_NONCE + '=')]
                    observed_args = without_codex_folder_args(argv, record['worktree']) if record['role'] == 'lead' else argv
                    if (observed_args[1:] not in accepted_args
                            or (expected_args[:2] != ['resume', record['provider_session']] and process != previous
                                and (not record.get('status_nonce')
                                     or codex_nonce != [ROLE_LAUNCH_NONCE + '=' + record['status_nonce']]))):
                        raise unfenced
                if claude_installer_pipe:
                    installer_claude_exe = _process_executable_id(entry['path'], budget.call)
                    if installer_claude_exe != entry['exe_id']:
                        raise _standing_session_conflict(entry, 'role_session_live_elsewhere')
                observed_row = row
                observed_entry = entry
                observed = {'process': process, 'handle': entry['handles'][0] if len(entry['handles']) == 1 else None,
                            'pane_key': entry['pane_keys'][0] if len(entry['pane_keys']) == 1 else None, 'argv': argv,
                            'scope': [role_browser_env(record['role'])['OM_BROWSER_SCOPE']]}
            if codex_tabs:
                sessions = _standing_pty_sessions(record, budget=budget) if observed_entry else []
                for entry in codex_tabs:
                    if not _independent_codex_tab(entry, observed_entry, record, session_identities, sessions,
                                                  budget=budget, proc=proc):
                        raise _standing_session_conflict(entry, 'role_session_live_elsewhere')
            caller = budget.call(_rebind_live_process, os.getpid(), proc=proc) if session_helpers else None
            for entry in session_helpers:
                helper = entry['row']
                current = budget.call(_rebind_live_process, helper['pid'], proc=proc)
                if current is None:
                    _verify_census_exit(helper['pid'], helper['start_ticks'], proc=proc, budget=budget)
                    continue
                if current['uid'] != helper['uid'] or current['start_ticks'] != helper['start_ticks']:
                    raise _standing_session_conflict(entry, 'role_session_live_elsewhere')
                if installer_process is not None and entry['holds_transcript']:
                    raise _standing_session_conflict(entry, 'role_session_live_elsewhere')
                bundled = helper['pid'] in bundled_helpers
                if bundled and installer_process is None:
                    # A tool shell can have its own kernel session. Pin the applet
                    # to the exact executable and live lineage of the fenced seat.
                    path, read = entry['path'], budget.call
                    try:
                        if (observed_entry and entry['exe_id'] == observed_entry['exe_id']
                                and _verified_process_lineage(helper, observed['process'], budget=budget, proc=proc)
                                and not transcript(entry)
                                and read(_claude_ugrep_argv0, path)
                                and _process_executable_id(path, read) == entry['exe_id']
                                and _process_executable_id(observed_entry['path'], read) == entry['exe_id']
                                and read(process_stat, helper['pid'], proc=proc, include_session=True) == helper):
                            continue
                    except (FileNotFoundError, ProcessLookupError):
                        _verify_census_exit(helper['pid'], helper['start_ticks'], proc=proc, budget=budget)
                        continue
                    raise _standing_session_conflict(entry, 'role_session_live_elsewhere')
                if ((not bundled and _installer_lineage(helper, installer_process, budget=budget, proc=proc))
                        or _installer_output_filter(entry, entries, installer_process,
                                                    observed['process'] if observed else None,
                                                    budget=budget, proc=proc, transcript=transcript,
                                                    claude_exe=installer_claude_exe)):
                    try:
                        if (_process_executable_id(entry['path'], budget.call) != entry['exe_id']
                                or transcript(entry)
                                or _process_executable_id(entry['path'], budget.call) != entry['exe_id']):
                            raise _standing_session_conflict(entry, 'role_session_live_elsewhere')
                    except (FileNotFoundError, ProcessLookupError):
                        _verify_census_exit(helper['pid'], helper['start_ticks'], proc=proc, budget=budget)
                        continue
                    continue
                if bundled:
                    raise _standing_session_conflict(entry, 'role_session_live_elsewhere')
                # Shell, sudo and CLI descendants may carry only the provider's task output.
                if entry['session_in_argv'] is False and any(
                        anchor and _verified_process_lineage(helper, anchor, budget=budget, proc=proc)
                        for anchor in (observed['process'] if observed else None, caller)):
                    continue
                if (entry['session_in_argv'] and observed
                        and _standing_path_reference(entry, record['provider_session'], budget=budget)
                        and _verified_process_lineage(helper, observed['process'], budget=budget, proc=proc)):
                    continue
                if (route['agent'] == 'codex' and observed_row and helper['pid'] == observed_row['parent']
                        and helper['tty'] == observed_row['tty'] and entry['cwd'] == record['worktree']):
                    try:
                        argv = budget.call(process_arguments, entry['path'])
                    except (FileNotFoundError, ProcessLookupError):
                        _verify_census_exit(helper['pid'], helper['start_ticks'], proc=proc, budget=budget)
                        continue
                    if len(argv) >= 2 and pathlib.Path(argv[1]).resolve() == codex_launcher:
                        continue
                if budget.call(_rebind_live_process, helper['pid'], proc=proc) is not None:
                    raise _standing_session_conflict(entry, 'role_session_live_elsewhere')
                _verify_census_exit(helper['pid'], helper['start_ticks'], proc=proc, budget=budget)
            if previous is not None and (not observed or previous != observed['process']):
                raise RoleProblem('held', 'role_session_live_elsewhere', 'Another live process holds this role or its session.')
            if observed_row is not None and (
                budget.call(process_stat, observed_row['pid'], proc=proc, include_session=True) != observed_row
            ):
                raise RecordError('The fenced role process changed.')
            if (installer_claude_exe is not None
                    and _process_executable_id(observed_entry['path'], budget.call) != installer_claude_exe):
                raise _standing_session_conflict(observed_entry, 'role_session_live_elsewhere')
            return observed

        scan_state = {'sleeps': 0, 'exiting_slept': False}
        attempt = 0
        while True:
            scan_state['exiting_slept'] = False
            try:
                return observe_once(attempt, scan_state)
            except (OSError, ValueError, KeyError, TypeError, Refused, RoleProblem, subprocess.TimeoutExpired) as error:
                limit = _standing_census_retry_limit(
                    error, is_owner=is_owner, exiting_slept=scan_state['exiting_slept'],
                )
                if budget.clock() >= budget.deadline or scan_state['sleeps'] >= limit:
                    raise
                budget.call(time.sleep, min(0.05, budget.remaining() / 4))
                scan_state['sleeps'] += 1
                attempt += 1
    except (OSError, ValueError, KeyError, TypeError, Refused, RoleProblem, subprocess.TimeoutExpired) as error:
        timed_out = isinstance(error, subprocess.TimeoutExpired) or budget.clock() >= budget.deadline
        if isinstance(error, RoleProblem) and (error.code != 'launcher_inventory_unknown' or not timed_out):
            raise
        census = (STANDING_CENSUS_TIMEOUT if timed_out else
                  getattr(error, 'census', 'pid=unknown field=inventory cause=unverified'))
        raise RoleProblem('held', 'rebind_process_unverified',
                          'The live process inventory for this role could not be verified.',
                          conflict=census) from None


def settled_standing_role(record):
    """Whether a protected role record carries the launcher inputs needed for process verification."""
    if not record or record.get('role') not in ACTIVE_ROLES:
        return False
    try:
        place = placement(record['role'], record.get('project'))
    except RecordError:
        return False
    route = _route(record.get('effective_route'))
    nonce = record.get('status_nonce')
    return (record.get('state') in ('running', 'parked', 'retired') and record.get('host') == 'local'
            and all(record.get(key) == place[key] for key in ('worktree', 'branch'))
            and not any(record.get(key) is not None for key in ('pending', 'retire_close', 'session_conflict'))
            and bool(UUID_RE.fullmatch(str(record.get('boot_id'))))
            and bool(RUN.fullmatch(str(record.get('run'))))
            and (bool(NONCE_RE.fullmatch(str(nonce))) or (route and route['agent'] == 'codex' and nonce is None))
            and bool(SESSION.fullmatch(str(record.get('provider_session'))))
            and record.get('requested_provider_session') in (None, record['provider_session'])
            and route is not None and route['agent'] in ('claude', 'codex') and record.get('requested_route') == route)


def role_layout_warnings(record, observed, pane, run_holder, *, generation=None, run_pane_key=None, inspect_only=False):
    """Compare optional Orca observations without granting or withholding standing-role identity."""
    pane = pane or {}
    warnings = []
    tab, leaf = pane.get('tabId'), pane.get('leafId')
    pane_layout = f'{tab}:{leaf}' if tab and leaf else None
    if not pane_layout or (observed.get('pane_key') and pane_layout != observed['pane_key']):
        warnings.append('Orca tabId/leafId missing or different')
    if pane.get('paneKey') not in (None, pane_layout):
        warnings.append('Orca paneKey differs from tabId/leafId')
    if not pane.get('incarnationId') or pane['incarnationId'] != record.get('incarnation'):
        warnings.append('Orca incarnation missing or different')
    if not run_holder or run_holder != observed.get('handle'):
        warnings.append('Orca Run holder missing or different')
        if not inspect_only and RUN.fullmatch(str(record.get('run'))):
            warnings.append(f"To bind an existing retained Run, run orca orchestration run-use --id {record['run']} "
                            "from this seat's own pane")
    if run_pane_key and run_pane_key != pane_layout:
        warnings.append('Orca Run paneKey differs from the tab layout')
    if not _usable_role_run_generation(record, generation):
        warnings.append('Orca Run generation missing, invalid or older than recorded')
    if warnings:
        logging.getLogger(__name__).warning('%s/%s: %s', record['role'], record.get('project'), '. '.join(warnings))
    return warnings


def _usable_role_run_generation(record, generation):
    saved = record.get('run_generation')
    return (type(generation) is int and generation >= 0
            and (saved is None or (type(saved) is int and 0 <= saved <= generation)))


@dataclass(frozen=True)
class RunView:
    """One side of a Run binding: its holder, generation and recorded pane. All None means no Run."""
    holder: str | None = None
    generation: int | None = None
    pane_key: str | None = None


def run_view(run, run_id):
    """Orca's active binding of this exact Run, or None when the row does not prove one."""
    binding = _role_run_binding(run, run_id)
    return RunView(*binding, run.get('coordinator_pane_key')) if binding else None


def run_coordinator_handles(run_id, *, db=None):
    """The terminals Orca has registered as coordinators of this Run, or None when that cannot be read.

    Lead asks and replies settle on this table (#872). Orca's Run replies do not carry it."""
    from om_core import _open_orca_db_ro

    try:
        with contextlib.closing(_open_orca_db_ro(db or c.HOME / '.config/orca/orchestration.db')) as conn:
            return frozenset(row[0] for row in conn.execute(
                'SELECT terminal_handle FROM run_coordinator_handles WHERE run_id = ?', (run_id,)))
    except (OSError, sqlite3.Error):
        return None


#: Why a live standing role is not associated with its pane and retained Run. The Orca facts in ROLE_UNREAD could not
#: be read; every other entry was read and differs.
ROLE_GAPS = {
    'terminal_unreadable': 'Orca did not answer for the role terminal.',
    'terminal_absent': 'Orca does not list the role terminal.',
    'terminal_disconnected': 'The role terminal is disconnected or orphaned.',
    'terminal_worktree_mismatch': 'The role terminal is not in the reserved local worktree.',
    'terminal_runtime_mismatch': 'The role record is from an earlier Orca runtime.',
    'terminal_unlinked': 'The live provider does not name the Orca terminal and pane it runs in.',
    'terminal_record_mismatch': 'The live provider is in a different terminal than the role record names.',
    'run_unreadable': 'Orca did not prove the retained Run.',
    'run_holder_missing': 'The retained Run has no coordinator terminal.',
    'run_holder_mismatch': 'Another terminal holds the retained Run.',
    'run_generation_older': 'The retained Run has an older generation than recorded.',
    'run_current_unverified': 'Orca did not say which Run the role terminal is on.',
    'run_current_mismatch': 'The role terminal is on a different Run, or on none.',
    'run_pane_mismatch': 'The retained Run names a different pane.',
    'terminal_pane_mismatch': 'The role terminal layout differs from the live provider pane.',
    'terminal_incarnation_mismatch': 'The role terminal was replaced since it was recorded.',
    'run_handles_unverified': 'The terminals registered for the retained Run could not be read.',
    'run_handle_unregistered': 'The role terminal is not registered as a coordinator of its retained Run.',
}
ROLE_UNREAD = frozenset({'terminal_unreadable', 'run_unreadable', 'run_current_unverified', 'run_handles_unverified'})


def role_link_gap(record, observed):
    """Why the live process does not itself name the terminal its protected record is bound to, or None when it does.

    The record never fills in a link the process lacks: that would compare the record with itself."""
    if not observed.get('handle') or not observed.get('pane_key'):
        return 'terminal_unlinked'
    return 'terminal_record_mismatch' if observed['handle'] != record.get('terminal') else None


def role_association_gap(record, observed, pane, shown, read_current):
    """The first reason this live role is not associated with its pane and retained Run, or None when it is.

    Every BACK claim for a standing role rests on this one comparison. `observed` is the live process. `shown` is the
    retained Run as run-show reads it. `read_current` reads the Run the terminal is on, and only once the earlier
    facts agree. Both are RunViews; None is a failed read."""
    gap = role_link_gap(record, observed)
    if gap:
        return gap
    handle = observed['handle']
    if not pane:
        return 'terminal_absent'
    if pane.get('connected') is not True or pane.get('orphaned') is not False:
        return 'terminal_disconnected'
    if pane.get('executionHostId') != 'local' or pane.get('worktreePath') != record['worktree']:
        return 'terminal_worktree_mismatch'
    if shown is None:
        return 'run_unreadable'
    if shown.holder != handle:
        return 'run_holder_mismatch' if shown.holder else 'run_holder_missing'
    if not _usable_role_run_generation(record, shown.generation):
        return 'run_generation_older'
    current = read_current()
    if current is None:
        return 'run_current_unverified'
    if (current.holder, current.generation) != (shown.holder, shown.generation):
        return 'run_current_mismatch'
    layout = f"{pane['tabId']}:{pane['leafId']}" if pane.get('tabId') and pane.get('leafId') else None
    if any(key not in (None, layout) for key in (shown.pane_key, current.pane_key)):
        return 'run_pane_mismatch'
    if layout is None or pane.get('paneKey') not in (None, layout) or observed['pane_key'] != layout:
        return 'terminal_pane_mismatch'
    if record.get('incarnation') not in (None, pane.get('incarnationId')):
        return 'terminal_incarnation_mismatch'
    members = run_coordinator_handles(record['run'])
    if members is None:
        return 'run_handles_unverified'
    return None if handle in members else 'run_handle_unregistered'


def current_run_view(reply, run_id, runtime):
    """The Run a terminal is on, from its run-current reply: an empty view for none or another Run, None if unread."""
    from om_admin_fam_pod import _reply_runtime

    result = reply.get('result') if reply.get('ok') is True else None
    if not isinstance(result, dict) or 'run' not in result or _reply_runtime(reply) != runtime:
        return None
    run = result['run']
    return RunView() if run is None or isinstance(run, dict) and run.get('id') != run_id else run_view(run, run_id)


def _role_proof(adapter, record, observed, shown, run_reply):
    """Judge one live, fenced standing role from its terminal and Run replies, as `standing_role_readback` returns it."""
    from om_admin_fam_pod import _reply_runtime

    handle, run_id = observed.get('handle'), record['run']
    runtime, pane = _reply_runtime(shown), _native_field(shown, 'terminal')
    gone = shown.get('code') in ('terminal_handle_stale', 'terminal_not_found')
    gap = role_link_gap(record, observed)
    if gap:
        pass
    elif not runtime or not gone and (not isinstance(pane, dict) or pane.get('handle') != handle):
        gap = 'terminal_unreadable'
    elif record.get('orca_runtime') != runtime:
        gap = 'terminal_runtime_mismatch'
    else:
        gap = role_association_gap(
            record, observed, pane,
            run_view(_native_field(run_reply, 'run'), run_id) if _reply_runtime(run_reply) == runtime else None,
            lambda: current_run_view(_local_role_call(adapter, 'orchestration', 'run-current', '--from', handle),
                                     run_id, runtime))
    missing = director_catalog_gaps(record, observed.get('argv')) if record['role'] == 'director' else []
    unproved = ({'code': 'director_catalog_unverified',
                 'message': 'The live Director launch is missing ' + ', '.join(missing) + '.'} if missing
                else {'code': gap, 'message': ROLE_GAPS[gap]} if gap else None)
    return {'fenced': not missing, 'associated': gap is None, **({'unproved': unproved} if unproved else {})}


def _unproved(code, message):
    """The proof fields of a standing role whose live process was not proved."""
    return {'fenced': False, 'associated': False, 'unproved': {'code': code, 'message': message}}


def standing_role_readback(adapter, record, *, proc=pathlib.Path('/proc')):
    """Read now whether a standing role is back, and change nothing.

    `fenced` means the live provider carries the role launch fence and, for the Director, its full catalog.
    `associated` means its pane and retained Run agree from both sides. A role is back only with both; otherwise
    `unproved` holds the code and message of the first gap."""
    if not settled_standing_role(record) or record['state'] != 'running' or record['boot_id'] != st.boot_id():
        return _unproved('role_record_unsettled', 'The role record is not a settled running role on this boot.')
    try:
        observed = _reconcile_process_observation(record, proc=proc)
    except RoleProblem as problem:
        return _unproved(problem.code, problem.message)
    except (OSError, ValueError):
        return _unproved('rebind_process_unverified', 'The live standing-role process could not be read.')
    if not observed:
        return _unproved('rebind_process_unverified', 'No live OS provider proves this standing role.')
    return _role_proof(
        adapter, record, observed,
        _local_role_call(adapter, 'terminal', 'show', '--terminal', observed.get('handle') or record['terminal']),
        _local_role_call(adapter, 'orchestration', 'run-show', '--id', record['run']))


_CLAUDE_RULE_RE = re.compile(r'^─{12,}(?: .*─)?$')
_CLAUDE_QUOTA = r'━+(?: \d+%(?: (?:\d+d\d+h|\d+h\d{2}|\d+m))?(?: ⇄)?)?'
_CLAUDE_STATUS = re.compile(
    r'(?:status|◆ Analyst · [\w.-]+(?: · [\w.-]+)?|(?:claude-)?(?:opus|sonnet|haiku|fable)[-\w.]*'
    r"(?: · (?:(?:low|medium|high|xhigh|max)|\{'level': '(?:low|medium|high|xhigh|max)'\}))?"
    r'|(?:◆ (?:Director|Lead)(?:·[\w.-]+)?|[\w./-]+(?:·[\w./-]+)?|\?)'
    r'(?:·⎇ [\w./-]+)?(?:·#\d+[✓✗…✎]?)?'
    r' (?:claude-)?(?:opus|sonnet|haiku|fable)(?:[ -]\d+(?:[.-]\d+)*)?(?: (?:low|medium|high|xhigh|max))?'
    rf' ctx ━+(?: 5h {_CLAUDE_QUOTA})?(?: 7d {_CLAUDE_QUOTA})?'
    r'(?: ⏱ \d+(?:m|h\d{1,2}m?))?(?: \+\d+ −\d+)?'
    r'|\? for shortcuts|(?:⏵⏵ )?(?:bypass permissions|accept edits) on'
    r'(?: \(shift\+tab to cycle\))?(?: · (?:← \d+ agents?|⧉ \d+))?'
    r'|(?-i:⏵⏵ bypass permissions on \(shift\+tab to cycle\) · ⧉ [^\r\n]+))', re.I)
_CODEX_SHORTCUTS = re.compile(r'← for agents · \? for shortcuts(?:\s+⚠ \d+ warnings? · f2 to view)?')
_CODEX_GAUGE = (r'(?:(?:Context\s+)?\d+%\s+(?:left|used)|(?:5h|weekly)\s+\d+%\s+left'
                r'|\d+(?:\.\d+)?[KM]?\s+window|Tasks\s+\d+/\d+)')
_CODEX_WORKTREE_ROW = re.compile(
    r'(?:gpt-\d|o\d)[\w.-]*\s+(?:low|medium|high|xhigh|max)\s+·\s+~?/[\w./-]+'
    # Only a known branch or a gauge may end the suffix. A thread name alone could be draft text.
    r'(?P<suffix>(?:\s+·\s+(?!(?:press|select|choose)\b)[\w#./-]+(?: [\w#./-]+)*)?'
    rf'(?:(?:\s+·\s+[\w./-]+)?(?:\s+·\s+{_CODEX_GAUGE})+|\s+·\s+(?:main|master|orca/[\w./-]+)))?', re.I)


def _pane_turn_idle(adapter, pane) -> bool:
    """Whether Orca says this provider pane waits for input now. An unread or blocked pane does not."""
    waiting = pane.get('agentWait')
    if isinstance(waiting, dict) and str(waiting.get('state') or '').lower() in ('running', 'working', 'busy'):
        return False
    wait = _native_field(_local_role_call(adapter, 'terminal', 'wait', '--terminal', pane['handle'],
                                          '--for', 'tui-idle', '--timeout-ms', '1'), 'wait')
    return isinstance(wait, dict) and wait.get('satisfied') is True and not wait.get('blockedReason')


def composer_gap(frame, pane) -> str | None:
    """Why this rendered screen does not prove an empty input line in the pane, or None when it does.

    It reads Claude, Codex and OS's own zsh prompt. Only the fixed Codex placeholder with its full
    status and shortcut hints is distinguishable from ordinary prompt text."""
    agent = pane.get('agentIdentity')
    unread = 'composer_state_unverified'
    if (not complete_display_screen(frame, pane['handle']) or frame.get('source') != 'screen'
            or frame.get('limited') is not False or frame.get('status') not in (None, 'running')):
        return unread
    if frame.get('busy') is True:
        return 'seat_mid_turn'
    if frame.get('draft') or frame.get('pendingInput'):
        return 'unsent_composer_text'
    meta = frame.get('tailRows')
    if any('\x1b' in row for row in frame['tail']) or meta is not None and (
            not isinstance(meta, list) or len(meta) != len(frame['tail'])):
        return unread
    rows = [row.strip() for row in frame['tail']]
    filled = [index for index, row in enumerate(rows) if row]
    wrapped = lambda index: bool(meta) and isinstance(meta[index], dict) and meta[index].get('wrapped') is True
    if not filled:
        return unread
    if agent == 'claude':
        rules = [index for index in filled if _CLAUDE_RULE_RE.fullmatch(rows[index])]
        inside = range(rules[-2] + 1, rules[-1]) if len(rules) > 1 else ()
        typed = [index for index in inside if rows[index]]
        if not typed:
            return unread
        if len(typed) == 1 and rows[typed[0]] == '❯':
            footer = [i for i in filled if i > rules[-1]]
            if (not footer or len(footer) > 2 or any(not _CLAUDE_STATUS.fullmatch(rows[i]) for i in footer)
                    or any(wrapped(i) for i in range(rules[-2], len(rows)))):
                return unread
            return None
        return 'unsent_composer_text' if len(typed) > 1 or rows[typed[0]].startswith('❯') else unread
    if agent == 'codex':
        prompts = [index for index in filled[-6:] if rows[index].startswith('\u203a')]
        if not prompts:
            return unread
        prompt = prompts[-1]
        below = [i for i in filled if i > prompt]
        # Only a continuation of the worktree status may wrap. Never join a draft to the prompt.
        continuation = below[1] if len(below) == 3 and below[1] == below[0] + 1 else None
        if any(wrapped(i) for i in range(prompt, len(rows)) if i != continuation):
            return 'unsent_composer_text'
        if (rows[prompt] in ('›', '› Ask Codex to do anything') and len(below) in (2, 3)
                and _CODEX_SHORTCUTS.fullmatch(rows[below[-1]])):
            status = rows[below[0]]
            if len(below) == 2 and (FOOTER_ROW.fullmatch(status) or _CODEX_WORKTREE_ROW.fullmatch(status)):
                return None
            if continuation is not None:
                rest = rows[continuation]
                joined = _CODEX_WORKTREE_ROW.fullmatch(status + rest)
                if (_CODEX_WORKTREE_ROW.fullmatch(status + ' ' + rest)
                        or joined and (wrapped(continuation) or joined['suffix'])):
                    return None
        if rows[prompt] != '›' or len(below) > 1:
            return 'unsent_composer_text'
        # Shortcut hints and display-only model lines can themselves be lines of a multiline draft.
        return None if below and FOOTER_ROW.fullmatch(rows[below[0]]) else unread
    # The prompt of the installed zshrc names the directory and ends with its separator; typed text follows that.
    last, separator = rows[filled[-1]], '\ue0b0'
    if agent not in (None, '', 'shell') or not set(last.split()) & {_home_path(pane['worktreePath']), separator}:
        return unread
    if not last.endswith(separator) or wrapped(filled[-1]):
        return 'unsent_composer_text'
    directory = re.escape(_home_path(pane['worktreePath']))
    prompt = (rf'(?:✘\s+(?:{separator}\s+)?)?{directory}\s+{separator}'
              rf'(?:\s+(?:[\ue0a0\u21b0\u21b1\u21c5]\s+)?[\w./-]+(?:\s+(?:±|✚|±✚|✚±))?\s+{separator})?')
    return None if re.fullmatch(prompt, last) else unread


def _home_path(path: str) -> str:
    """A directory as a shell prompt shows it."""
    home = str(c.HOME)
    return '~' + path.removeprefix(home) if path.startswith(home + '/') else path


#: The grey hint in the input line of Claude's own list of sessions. Orca reports it as a draft.
CLAUDE_SESSION_LIST_HINT = 'describe a task for a new session'


def _shows_session_list(screen, pane) -> bool:
    return (pane.get('agentIdentity') == 'claude' and screen.get('draft') == CLAUDE_SESSION_LIST_HINT
            and not screen.get('pendingInput'))


def require_empty_composer(adapter, pane, runtime) -> None:
    """Hold unless the pane's screen, read now on this runtime, proves that nothing is typed in it."""
    from om_admin_fam_pod import _reply_runtime

    listed = _shows_session_list(pane, pane)
    gap = 'unsent_composer_text' if pane.get('draft') or pane.get('pendingInput') else None
    if gap is None:
        reply = _local_role_call(adapter, 'terminal', 'read', '--terminal', pane['handle'], '--screen', '--limit', '2000')
        frame = _native_field(reply, 'terminal') if _reply_runtime(reply) == runtime else None
        gap = composer_gap(frame, pane)
        listed = isinstance(frame, dict) and _shows_session_list(frame, pane)
    if listed:
        raise RoleProblem('held', 'claude_session_list_open', f"Pane {pane['handle']} shows Claude's list of sessions, where "
                          '/exit would start a new session. Open the seat\'s own conversation there, or end that Claude, '
                          'then run sudo omctl host orca resume-owed apply.')
    if gap:
        raise RoleProblem('held', gap, f"Pane {pane['handle']} does not prove an empty input line (typed or suggested text counts as "
                                        'text); nothing was typed.')


def _require_no_background_work(proc_info: dict, route: dict, session: str, *,
                                proc: pathlib.Path = pathlib.Path('/proc')) -> None:
    """Hold unless the exact provider process has no running child work (normal idle Claude services excepted)."""
    from om_admin_fam_pod import LauncherScan
    from om_coordinator_launch import _identity

    if not _identity(proc_info) or proc_info['pid'] <= 1:
        raise RoleProblem('held', 'background_work_unverified', 'Provider process identity unavailable for background-work check.')
    pid, start_ticks = proc_info['pid'], proc_info['start_ticks']
    budget = LauncherScan()
    read = budget.call

    def direct_children(parent_pid: int) -> list[int]:
        task_dir = proc / str(parent_pid) / 'task'
        if not task_dir.is_dir():
            raise OSError('Missing task directory.')
        kids = []
        for tid_dir in read(task_dir.iterdir):
            budget.entry()
            raw = read((tid_dir / 'children').read_bytes)
            if len(raw) > 4096:
                raise ValueError('Child process list too large.')
            kids.extend(int(token) for token in raw.split())
        return kids

    try:
        if read(process_stat, pid, proc=proc, include_session=True).get('start_ticks') != start_ticks:
            raise RoleProblem('held', 'role_pane_changed', 'The provider process changed while checking background work.')
        queue, seen = direct_children(pid), {pid}
        while queue:
            child_pid = queue.pop(0)
            if child_pid in seen:
                continue
            seen.add(child_pid)
            budget.entry()
            child_row = read(process_stat, child_pid, proc=proc, include_session=True)
            if route.get('agent') == 'claude' and _idle_claude_service(proc / str(child_pid), child_row, session, proc=proc, budget=budget):
                queue.extend(direct_children(child_pid))
                continue
            raise RoleProblem('held', 'seat_background_work', f'The seat has running background work (child pid {child_pid}); nothing was restarted.')
        if read(process_stat, pid, proc=proc, include_session=True).get('start_ticks') != start_ticks:
            raise RoleProblem('held', 'role_pane_changed', 'The provider process changed while checking background work.')
    except RoleProblem:
        raise
    except (OSError, ValueError, KeyError, TypeError, RecordError, subprocess.TimeoutExpired):
        raise RoleProblem('held', 'background_work_unverified', 'Could not verify absence of background work; nothing was restarted.') from None


def _verify_idle_seat_for_restart(adapter, runtime: str, existing: dict, route: dict, *,
                                  expected_provider=None) -> dict:
    """Prove one live seat is exact, unique, idle, has no background child work, and has an empty input line."""
    from om_admin_fam_pod import _reply_runtime
    from om_coordinator_launch import _identity

    show_reply = _local_role_call(adapter, 'terminal', 'show', '--terminal', existing['terminal'])
    pane = _native_field(show_reply, 'terminal')
    if (_reply_runtime(show_reply) != runtime or not _exact_role_pane(pane, existing)
            or pane.get('connected') is not True or pane.get('orphaned') is not False):
        raise RoleProblem('held', 'role_pane_unverified', 'Orca did not prove the exact connected role pane for restart.')
    if not _only_listed_role_tab(adapter, runtime, pane):
        raise RoleProblem('held', 'role_pane_conflict', 'The reserved role workspace has an unexpected or duplicate tab.')
    pane_state, pane_proc = _inspect_live_role_pane(adapter, runtime, pane, existing, route)
    if pane_state != 'live_provider':
        raise RoleProblem('held', 'restart_seat_unverified', 'The recorded role pane does not hold the live provider process.')
    if not _identity(pane_proc) or pane_proc['pid'] <= 1:
        raise RoleProblem('held', 'provider_process_unverified', 'The recorded provider process identity could not be verified.')
    if expected_provider is not None and (
            not _identity(expected_provider)
            or (pane_proc['pid'], pane_proc['start_ticks']) != (expected_provider['pid'], expected_provider['start_ticks'])):
        raise RoleProblem('held', 'role_pane_changed', 'The recorded provider process changed before restart.')
    _require_no_background_work(pane_proc, route, existing['provider_session'])
    waiting = pane.get('agentWait')
    if isinstance(waiting, dict) and str(waiting.get('state') or '').lower() in ('running', 'working', 'busy'):
        raise RoleProblem('held', 'seat_mid_turn', 'The seat is busy mid-turn; nothing was restarted.')
    wait_reply = _local_role_call(adapter, 'terminal', 'wait', '--terminal', pane['handle'], '--for', 'tui-idle', '--timeout-ms', '1')
    wait = _native_field(wait_reply, 'wait')
    if _reply_runtime(wait_reply) != runtime or not isinstance(wait, dict):
        raise RoleProblem('held', 'idle_state_unverified', 'Orca did not prove whether the seat is idle; nothing was restarted.')
    if wait.get('satisfied') is not True or wait.get('blockedReason'):
        raise RoleProblem('held', 'seat_mid_turn', 'The seat is busy or not idle; nothing was restarted.')
    require_empty_composer(adapter, pane, runtime)
    return pane_proc


def _prove_idle_shell_process(pane, *, proc=pathlib.Path('/proc')) -> dict:
    """Hold unless the pane's one foreground process is an owner shell in its worktree."""
    from om_admin_fam_pod import LauncherScan
    from om_coordinator_launch import Refused, analyst_pane_matches

    budget = LauncherScan()
    read = budget.call
    shells = []
    try:
        service, uid = read(orca_service_group_before, budget.deadline), c.uidgid()[0]
        if not service:
            raise RecordError('Orca service is unavailable.')
        _, control_group = service
        for path in proc.iterdir():
            budget.entry()
            if not path.name.isdecimal() or int(path.name) <= 1:
                continue
            try:
                row = read(process_stat, int(path.name), proc=proc, include_session=True)
                if row['uid'] != uid or is_phone_container_process(path, row, budget=budget):
                    continue
                if (row['group'] == row['foreground'] and row['group'] > 0 and row['tty']
                        and read(os.readlink, path / 'cwd') == pane['worktreePath']
                        and read(analyst_pane_matches, path, pane, unique=True)
                        and read(in_orca_service, row['pid'], control_group, proc=proc)):
                    if pathlib.Path(read(os.readlink, path / 'exe')).name != 'zsh':
                        raise RecordError('Not a shell.')
                    shells.append(row)
            except (FileNotFoundError, ProcessLookupError, Refused, RecordError):
                if read(_rebind_live_process, int(path.name), proc=proc) is not None:
                    raise
        if len(shells) != 1:
            raise RoleProblem('held', 'shell_not_idle', 'The pane does not have one idle foreground zsh; nothing was typed.')
        if (not read(in_orca_service, shells[0]['pid'], control_group, proc=proc)
                or read(orca_service_group_before, budget.deadline) != service):
            raise RecordError('Orca service changed during verification.')
    except (OSError, ValueError, Refused):
        raise RoleProblem('held', 'shell_not_idle', 'The idle shell process could not be verified; nothing was typed.') from None
    return shells[0]


def require_idle_shell(adapter, pane, runtime, *, proc=pathlib.Path('/proc')) -> dict:
    """Hold unless this connected pane, just read, is at an empty shell prompt where a command can be typed."""
    if pane.get('agentIdentity') not in (None, '', 'shell'):
        raise RoleProblem('held', 'shell_not_idle', 'The pane is not at a shell.')
    require_empty_composer(adapter, pane, runtime)
    return _prove_idle_shell_process(pane, proc=proc)


@dataclass(frozen=True)
class RunSeat:
    """The exact live pane a retained Run may be bound to."""
    handle: str
    incarnation: str
    pane_key: str
    worktree: str
    runtime: str


def _answered(adapter, runtime, *words):
    """Orca's own answer to a read, on this runtime: a result or a definite refusal, or a hold."""
    from om_admin_fam_pod import _reply_runtime

    reply = _local_role_call(adapter, *words)
    if _reply_runtime(reply) != runtime or reply.get('ok') is not True and reply.get('outage') is not False:
        raise _rebind_hold('native_unavailable', 'Orca did not answer ' + ' '.join(words[:2]) + ' on this runtime.')
    return reply


def live_terminal(adapter, handle, runtime):
    """Read one terminal now. None only when Orca itself says the handle is gone; a failed read is a hold."""
    reply = _answered(adapter, runtime, 'terminal', 'show', '--terminal', handle)
    if reply.get('code') in GONE_TERMINAL_CODES:
        return None
    pane = _native_field(reply, 'terminal')
    if not isinstance(pane, dict) or pane.get('handle') != handle:
        raise _rebind_hold('native_unavailable', 'Orca did not prove terminal ' + handle + '.')
    return pane


def run_source_state(adapter, run_id, *, runtime, worktree, former, generation, seat=None):
    """Read a retained Run and its holder now: (its row, (holder, generation)), or a hold when it may not be taken.

    Its holder must be nobody, the seat's own live pane, or one of the seat's own `former` terminals that Orca proves
    gone. A read that failed proves neither."""
    reply = _answered(adapter, runtime, 'orchestration', 'run-show', '--id', run_id)
    if reply.get('ok') is False and reply.get('code') == 'run_not_found':
        raise RoleProblem('held', 'run_not_found',
                          'The retained Orca Run is absent. Recovery needs a verified replacement Run.')
    run = _native_field(reply, 'run')
    binding = _role_run_binding(run, run_id)
    if binding is None or type(generation) is int and binding[1] < generation:
        raise _rebind_hold('run_unverified', 'Orca did not prove the retained Run at its recorded generation or later.')
    holder = binding[0]
    if holder is not None and holder != seat:
        incarnations = {row.get('incarnation') for row in former if row.get('terminal') == holder}
        if not incarnations:
            raise _rebind_hold('run_conflict', 'The Run holder was never a terminal of this seat.')
        old = live_terminal(adapter, holder, runtime)
        if old is not None and _is_operator_close_pane(old, holder):
            known = sorted(inc for inc in incarnations if isinstance(inc, str) and inc)
            incarnation = old.get('incarnationId') if old.get('incarnationId') in known else (known[0] if known else None)
            closed_reason = operator_closed_reason(
                old, holder, incarnation=incarnation, pane_key=run.get('coordinator_pane_key'),
            )
            if closed_reason is None:
                old = None
            else:
                raise _rebind_hold('run_conflict', closed_reason)
        if old is not None and (old.get('connected') is not False or old.get('incarnationId') not in incarnations - {None}
                                or old.get('executionHostId') != 'local' or old.get('worktreePath') != worktree):
            raise _rebind_hold('run_conflict', 'Orca did not prove the previous Run holder gone.')
    return run, binding


def _closed_objective_run(run_id: str, *, objectives_dir=None, owner_uid=None) -> bool:
    """True only when Pod logs prove `run_id` belongs to objective(s) that are all closed, with zero read problems."""
    from om_pod_reads import Problem, pod_objectives_home, read_all_objective_logs

    if not isinstance(run_id, str) or not RUN.fullmatch(run_id):
        return False
    try:
        root = objectives_dir if objectives_dir is not None else pod_objectives_home(home=c.HOME)
        uid = c.uidgid()[0] if owner_uid is None else owner_uid
        folded, problems = read_all_objective_logs(root, owner_uid=uid)
    except (Problem, OSError, ValueError):
        return False
    if problems:
        return False
    matched = [row for row in folded if row.get('run') == run_id]
    return bool(matched) and all(row.get('closed') is True and row.get('state') != 'open' for row in matched)


def _run_seat_state_with_current(adapter, seat, run_id, *, former, generation, allow_closed_objective_run=False):
    """Read both sides of a Run and its seat now: `((holder, generation), current_run_id)`, or a hold when unsafe.

    Orca's run-use has no condition of its own: it detaches any other Run from the pane and takes the Run from its
    holder. So the pane must be on this Run, on none, or (when `allow_closed_objective_run` is True) on a Run whose
    Pod objective(s) are all proved closed. It is read both before and after the Run and its holder: a Run that
    claimed the pane during those reads is found by the last one."""
    pane = live_terminal(adapter, seat.handle, seat.runtime) or {}
    layout = f"{pane['tabId']}:{pane['leafId']}" if pane.get('tabId') and pane.get('leafId') else None
    if (pane.get('connected') is not True or pane.get('orphaned') is not False
            or pane.get('executionHostId') != 'local' or pane.get('worktreePath') != seat.worktree
            or not seat.incarnation or pane.get('incarnationId') != seat.incarnation
            or not layout or layout != seat.pane_key or pane.get('paneKey') not in (None, layout)):
        raise _rebind_hold('pane_unverified', 'Orca did not prove the exact live pane.')

    def on_run():
        reply = _answered(adapter, seat.runtime, 'orchestration', 'run-current', '--from', seat.handle)
        result = reply.get('result') if reply.get('ok') is True else None
        if not isinstance(result, dict) or 'run' not in result:
            raise _rebind_hold('run_unverified', 'Orca did not say which Run the pane is on.')
        current = result['run']
        if current is not None and (not isinstance(current, dict) or current.get('id') != run_id):
            other = current.get('id') if isinstance(current, dict) else None
            if not (allow_closed_objective_run and isinstance(other, str) and RUN.fullmatch(other)
                    and _closed_objective_run(other)):
                raise _rebind_hold('run_conflict', 'The pane is on another Run, which stays bound to it.')
        return current

    on_run()
    run, binding = run_source_state(adapter, run_id, runtime=seat.runtime, worktree=seat.worktree, former=former,
                                    generation=generation, seat=seat.handle)
    current = on_run()
    current_id = current.get('id') if isinstance(current, dict) else None
    other_closed = allow_closed_objective_run and isinstance(current_id, str) and current_id != run_id
    if other_closed:
        agree = binding[0] != seat.handle or _run_matches(run, run_id, binding, seat.pane_key)
    elif binding[0] != seat.handle:
        # A pane Orca kept answers with the seat's own Run while that Run still names the pane's former handle.
        agree = current is None or binding[0] is not None and _run_matches(
            current, run_id, binding, run.get('coordinator_pane_key'))
    else:
        agree = all(_run_matches(row, run_id, binding, seat.pane_key) for row in (run, current))
    if not agree:
        raise _rebind_hold('run_conflict', 'The pane and the retained Run do not name each other.')
    return binding, current_id


def run_seat_state(adapter, seat, run_id, *, former, generation):
    """Read both sides of a Run and its seat now: (holder, generation), or a hold when binding it would be unsafe."""
    return _run_seat_state_with_current(adapter, seat, run_id, former=former, generation=generation)[0]


def reassociate_run(adapter, seat, run_id, *, former, generation, guard, post_check=None,
                    allow_closed_objective_run=False):
    """Give a seat that is back in its pane its retained Run, and return the generation both sides then agree on.

    Every recovery that only binds uses this: standing roles and coordinators. `guard` holds the caller's authority,
    record and process checks around the one write. Both sides are read before it and again inside it, and the result
    comes from a readback alone, so a lost reply settles itself. A pane that already holds the Run is bound again when
    Orca never registered it, because asks and replies settle on that registration. A RoleProblem says why not; its
    outcome is `unknown` when Orca took the write and the readback does not prove it. A seat that has all of that
    already is only read."""
    if allow_closed_objective_run:
        read_before = lambda: _run_seat_state_with_current(
            adapter, seat, run_id, former=former, generation=generation, allow_closed_objective_run=True)
        read_after = read_before
    else:
        read_before = lambda: (run_seat_state(adapter, seat, run_id, former=former, generation=generation), run_id)
        read_after = read_before
    before_state, registered = read_before(), run_coordinator_handles(run_id)
    before, before_current = before_state
    if registered is None:
        raise _rebind_hold('run_handles_unverified', ROLE_GAPS['run_handles_unverified'])
    if before[0] == seat.handle and before_current == run_id and seat.handle in registered:
        return before[1]

    @contextlib.contextmanager
    def boundary():
        with guard():
            if read_before() != before_state:
                raise _rebind_hold('run_conflict', 'The pane or the retained Run changed before Run use.')
            if callable(post_check):
                post_check()
            yield

    reply = _local_role_call(adapter, 'orchestration', 'run-use', '--id', run_id, '--from', seat.handle,
                             write=True, guard=boundary)
    try:
        after, after_current = read_after()
    except RoleProblem as problem:
        raise RoleProblem('unknown', 'run_use_unverified', 'Run use was sent, but not read back. ' + problem.message) from None
    if after[0] == seat.handle and after_current == run_id and seat.handle in (run_coordinator_handles(run_id) or ()):
        return after[1]
    if (after, after_current) == before_state and reply.get('ok') is not True:
        raise _rebind_hold('run_use_refused', 'Orca did not bind the retained Run (' + str(reply.get('code') or 'no answer') + ').')
    raise RoleProblem('unknown', 'run_use_unverified', 'Orca accepted Run use, but its readback does not prove it.')


def _orca_start_ticks(*, proc=pathlib.Path('/proc'), service=None) -> int | None:
    """Kernel start_ticks of the running orca-serve.service MainPID, or None when unreadable."""
    from om_orca_proc import _service

    if service is None and pathlib.Path(proc) != pathlib.Path('/proc'):
        return None
    try:
        facts = (_service if service is None else service)()
        pid = int(facts.get('MainPID') or 0)
        if facts.get('ActiveState') != 'active' or pid <= 1:
            return None
        ticks = process_stat(pid, proc=proc).get('start_ticks')
        return int(ticks) if ticks and str(ticks).isdecimal() else None
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return None


def process_older_than_orca(process, *, proc=pathlib.Path('/proc'), service=None) -> bool:
    """True only when the seat's live process positively started before the running Orca service.

    When process or Orca age cannot be read, returns False so the seat is still woken."""
    if not isinstance(process, dict):
        return False
    ticks = process.get('start_ticks')
    if not ticks or not str(ticks).isdecimal():
        return False
    orca_ticks = _orca_start_ticks(proc=proc, service=service)
    return orca_ticks is not None and int(ticks) < orca_ticks


def wake_waiting_mail(adapter, run_id, handle, runtime, *, always: bool = False,
                      process=None, proc=pathlib.Path('/proc'), service=None) -> str:
    """Send one short wake mail (`--type handoff`) to the Run of a returned seat. Returns what went wrong, or ''.

    Seats whose live process is older than the running Orca start never stopped and get no wake mail. Otherwise,
    waiting mail always gets a handoff wake, and a newly returned seat (`always=True`) gets one even when no unread
    mail waits. When process age cannot be read, the seat is woken. A repeat for the same tab and Orca start carries
    the same retry request."""
    from om_admin_fam_pod import send_to_run
    from om_seat_report import _peek_coordinator_unread_mail

    mail = _peek_coordinator_unread_mail(adapter, run_id, handle)
    if mail.get('unreadable'):
        return f'The waiting mail of {run_id} is unreadable.'
    unread = bool(mail['unread_mail_count'])
    if not unread and not always:
        return ''
    if not always and process_older_than_orca(process, proc=proc, service=service):
        return ''
    request = str(uuid.uuid5(uuid.NAMESPACE_URL, f'ce-seat-back:{runtime}:{run_id}:{handle}'))
    subject = 'Your seat is back: mail waits' if unread else 'Your seat is back'
    body = ('Mail arrived while this seat was down. Read all of it with `orca orchestration check`.'
            if unread else
            'This seat returned after an Orca restart. Read any waiting mail with `orca orchestration check` and continue.')
    try:
        sent = send_to_run(adapter, run_id, subject, body, retry_request=request, wake=True)
    except (OSError, ValueError, subprocess.SubprocessError) as error:  # The seat is back; a lost mail never undoes that.
        sent = {'state': 'unknown', 'code': type(error).__name__}
    if sent['state'] == 'verified':
        return ''
    prefix = f'Mail waits on {run_id}, and the seat' if unread else f'The seat on {run_id}'
    return f'{prefix} could not be told ({sent.get("code")}).'


#: The gaps a Run reassociation closes. Any other gap says the seat or its Run is not the recorded one.
BINDABLE_GAPS = frozenset({'run_holder_missing', 'run_holder_mismatch', 'run_handle_unregistered'})


def _former_terminals(record):
    """The terminals the protected record says this role held its retained Run in before."""
    bindings = [entry.get(key) for entry in record.get('runtime_history') or () if isinstance(entry, dict)
                for key in ('prior', 'previous')]
    return [row for row in bindings if isinstance(row, dict) and row.get('terminal') != record.get('terminal')
            and all(row.get(key) == record.get(key) for key in ('role', 'project', 'worktree', 'run'))]


def _check_role_process(record, observed, *, proc):
    """Hold unless the observed process is still the live one. Safe inside the store lock: it starts no native unit."""
    if record['role'] == 'lead':
        process = observed['process']
        current = process_stat(process['pid'], proc=proc)
        same = current['uid'] == c.uidgid()[0] and current['start_ticks'] == process['start_ticks']
    else:
        same = standing_role_process(record, proc=proc) == observed
    if not same:
        raise _rebind_hold('process_unverified', 'The standing-role process changed during reconciliation.')


def _standing_seat_on_closed_objective(adapter, record) -> bool:
    """True only when `record`'s terminal is currently on a different Run whose Pod objective(s) are all closed."""
    from om_admin_fam_pod import _reply_runtime

    handle, runtime = record.get('terminal'), record.get('orca_runtime')
    if not handle or not runtime:
        return False
    reply = _local_role_call(adapter, 'orchestration', 'run-current', '--from', handle)
    if reply.get('ok') is not True or _reply_runtime(reply) != runtime:
        return False
    result = reply.get('result')
    current = result.get('run') if isinstance(result, dict) else None
    other = current.get('id') if isinstance(current, dict) else None
    return isinstance(other, str) and other != record.get('run') and _closed_objective_run(other)


def reassociate_role(records, adapter, record, proof, *, effect_check=None, proc=pathlib.Path('/proc')):
    """Bind the retained Run of a live, fenced role whose readback lacks only that: (its record, its new proof).

    The caller decides that this pass may write. A role that stays unproved keeps the first gap of a fresh readback,
    with what stopped the binding. `bind_unproved` marks a write Orca took without effect, which only an explicit
    retry repeats."""
    gap_code = (proof.get('unproved') or {}).get('code')
    if proof['fenced'] is not True or proof.get('bind_unproved'):
        return record, proof
    if gap_code == 'run_current_mismatch':
        if not _standing_seat_on_closed_objective(adapter, record):
            return record, proof
    elif gap_code not in BINDABLE_GAPS:
        return record, proof
    stopped, unproved = '', False
    try:
        observed = _reconcile_process_observation(record, proc=proc)
        if not observed or role_link_gap(record, observed):
            raise _rebind_hold('process_unverified', 'The live provider no longer names the recorded terminal.')
        attempt = _RoleLaunch(records, *identity(record['role'], record.get('project')), record, effect_check)

        @contextlib.contextmanager
        def guard():
            with attempt.guard():
                _check_role_process(record, observed, proc=proc)
                yield

        generation = reassociate_run(
            adapter, RunSeat(observed['handle'], record.get('incarnation'), observed['pane_key'], record['worktree'],
                             record.get('orca_runtime')),
            record['run'], former=_former_terminals(record), generation=record.get('run_generation'), guard=guard,
            allow_closed_objective_run=True)
        attempt.change(lambda row: row.update(run_generation=generation))
        record = attempt.saved
    except RoleProblem as problem:
        if problem.refused:
            from om_admin import Refusal
            raise Refusal(problem.code, problem.message) from problem
        stopped, unproved = problem.message, problem.outcome == 'unknown'
    except (OSError, ValueError, st.StoreError):
        stopped = 'The live process or the protected role record could not be read.'
    latest = standing_role_readback(adapter, record, proc=proc)
    if latest.get('unproved') and stopped:
        latest['unproved']['message'] += ' ' + stopped
        if unproved:
            latest['bind_unproved'] = True
    return record, latest


def _reassociated(records, adapter, result, *, effect_check=None, proc=pathlib.Path('/proc')):
    """A reconcile result with the Run given back, for a path that is allowed to write."""
    from om_admin import Refusal

    if not result.get('ok') or type(result.get('fenced')) is not bool or type(result.get('associated')) is not bool:
        return result
    record = result['record']
    try:
        record, proof = reassociate_role(records, adapter, record, recovered_role_proof(adapter, result, record),
                                         effect_check=effect_check, proc=proc)
    except Refusal as refused:
        return dict(_result('reconcile', record['role'], record.get('project'), record, outcome='held',
                            code=refused.code, message=str(refused)), fenced=refused.code)
    given = {'warnings': []} if proof['associated'] and not result['associated'] else {}  # They named the missing Run.
    return {**{key: value for key, value in result.items() if key != 'unproved'}, 'record': record, **proof, **given}


def recovered_role_proof(adapter, result, record, *, proc=pathlib.Path('/proc')):
    """The readback a reconcile already carries, or a fresh one for a path that only bound or launched the role."""
    if type(result.get('fenced')) is not bool or type(result.get('associated')) is not bool:
        return standing_role_readback(adapter, record, proc=proc)
    proof = {key: result[key] for key in ('fenced', 'associated', 'unproved', 'bind_unproved') if key in result}
    if not (proof['fenced'] and proof['associated']):
        proof.setdefault('unproved', {'code': 'run_unassociated' if proof['fenced'] else 'rebind_launch_unverified',
                                      'message': 'The role was adopted, but its launch fence and retained Run are not both proved.'})
    return proof


def proved_role_item(adapter, item, result, record, *, fallback, proc=pathlib.Path('/proc'), records=None,
                     effect_check=None):
    """A recovered role's report item with its proof: held, with the first gap, unless both sides are proved.

    With `records` and an `effect_check` the pass may write, so a role that only lacks its Run gets it back first."""
    proof = recovered_role_proof(adapter, result, record, proc=proc)
    if records is not None and effect_check is not None:
        record, proof = reassociate_role(records, adapter, record, proof, effect_check=effect_check, proc=proc)
        if 'run_generation' in item:
            item = dict(item, run_generation=record.get('run_generation'))
    unproved = proof.pop('unproved', None)
    return dict(item, **proof, **(dict(unproved, status='held', fallback=fallback) if unproved else {}))


def _reconcile_process_observation(record, *, proc):
    from om_admin_callers import _standing_caller_observation
    from om_hermes_broker import Refusal as BrokerRefusal

    if record['role'] != 'lead':
        return standing_role_process(record, proc=proc)
    try:
        return _standing_caller_observation(record, st.admission_deadline(), proc=proc,
                                            allow_absence=True, retry_on_timeout=False)
    except subprocess.TimeoutExpired:
        raise _rebind_hold('process_unverified', 'The bounded standing-role observation timed out.') from None
    except BrokerRefusal as error:
        raise RoleProblem('held', error.code, str(error), conflict=error.conflict) from None


def _reconcile_retired_absent(records, adapter, record, *, boot, effect_check, attempt_record, proc):
    from om_admin_fam_pod import _reply_runtime

    role, project = identity(record['role'], record.get('project'))
    same_boot = boot == record['boot_id']
    if not same_boot and not (UUID_RE.fullmatch(str(record.get('boot_id'))) and UUID_RE.fullmatch(str(boot))):
        raise _rebind_hold('record_unverified', 'The protected role binding has no valid boot identity.')
    run = record['run']
    old = record.get('terminal')

    def observe():
        if st.boot_id() != boot:
            raise _rebind_hold('record_unverified', 'The host boot identity changed during reconciliation.')
        if same_boot and not _prove_session_absent(record, proc=proc):
            raise _rebind_hold('process_unverified', 'The retired role session or handle is not positively absent.')
        reply = _local_role_call(adapter, 'orchestration', 'run-show', '--id', run)
        runtime = _reply_runtime(reply)
        if not runtime:
            raise _rebind_hold('run_runtime_unverified', 'Orca did not prove the Run runtime.')
        binding = _role_run_binding(_native_field(reply, 'run'), run)
        if binding is None:
            raise _rebind_hold('run_unverified', 'Orca did not prove an active Run, its holder and its generation.')
        holder, generation = binding
        if holder not in (None, old):
            raise _rebind_hold('run_conflict', 'Another terminal holds the retired role Run.')
        if not _usable_role_run_generation(record, generation):
            raise _rebind_hold('run_conflict', 'The retained Run has an older generation than recorded.')
        rows, _ = _rebind_inventory(adapter, runtime)
        if old in rows and rows[old].get('connected'):
            raise _rebind_hold('old_pane_unverified', 'The retired role pane is still connected.')
        if any(row['connected'] and row['worktreePath'] == record['worktree'] for row in rows.values()):
            raise _rebind_hold('pane_conflict', 'A live pane occupies the retired role worktree.')
        return runtime, holder, generation

    initial = observe()
    generation = initial[2]
    attempt = _RoleLaunch(records, role, project, attempt_record or record, effect_check)
    with attempt.guard():
        if observe() != initial:
            raise _rebind_hold('run_conflict', 'The retired role Run or runtime changed during reconciliation.')
        if record.get('run_generation') == generation:
            updated = records.get_locked(role, project, include_unstarted=True, strict=True)
        else:
            def update_generation(row):
                row['run_generation'] = generation

            updated = records.change_locked(role, project, update_generation)
    return _result('reconcile', role, project, updated, code='reconciled_retired', native_state='absent')


RECONCILE_FIELDS = ('state', 'terminal', 'pane_key', 'incarnation', 'provider_process', 'run_generation', 'orca_runtime',
                    'boot_id')


def reconcile_preview(role, project, *, store=None, native=None, proc=pathlib.Path('/proc')):
    """The fields `reconcile apply` would change in this record now, with old and new value. It writes nothing.

    `apply` computes them with the same code. A role that is not settled needs its write steps first, so nothing is
    guessed for it: `changes` is None and `changes_unread` says why. `run_returned` says that another terminal or none
    holds the role's Run, so apply also tries to give it back. For a lead, `sidebar_parent` names a planned sidebar
    parent move when `reconcile apply` would reparent the lead row."""
    try:
        record = RoleRecords(store or st.Store()).get(role, project)
        if record is None or not settled_standing_role(record):
            return {'changes': None, 'changes_unread': 'The role has no settled record, so only apply can tell.'}
        adapter = native or Native(project)
        seen = _reconcile_fenced_role(None, adapter, record, effect_check=None, proc=proc, preview=True)
    except PermissionError:
        return {'changes': None, 'changes_unread': 'Reading the role record needs sudo.'}
    except (RoleProblem, RecordError, OSError, ValueError, st.StoreError) as error:
        return {'changes': None, 'changes_unread': str(error)[:300]}
    if 'changes' not in seen:
        return {'changes': None, 'changes_unread': f"{seen['code']}: {seen['message']}"}
    out = {key: seen[key] for key in ('changes', 'run_returned')}
    if role == 'lead' and callable(getattr(adapter, 'preview_lead_parent', None)):
        try:
            move = adapter.preview_lead_parent(record, allow_director_move=True)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            out['sidebar_parent_unread'] = str(error)[:300]
            move = None
        if move is not None:
            out['sidebar_parent'] = move
    return out


def _reconcile_fenced_role(records, adapter, record, *, effect_check, proc=pathlib.Path('/proc'),
                           boot_only=False, observed=None, attempt_record=None, expected_runtime=None, preview=False,
                           repair_process=False, repair_only=False):
    from om_admin_fam_pod import _reply_runtime

    role, project = identity(record['role'], record.get('project'))
    result = lambda **fields: _result('reconcile', role, project, record, **fields)

    def lead_observation(proof=None):
        if proof is None:
            proof = _reconcile_process_observation(record, proc=proc)
        return proof if repair_only or not proof else {key: proof.get(key) for key in ('process', 'handle', 'pane_key')}

    try:
        boot = st.boot_id()
        if not boot:
            raise _rebind_hold('record_unverified', 'The protected role binding is from a different boot.')
        if not boot_only and boot != record['boot_id']:
            if record['state'] == 'retired' and not preview:
                return _reconcile_retired_absent(
                    records, adapter, record, boot=boot, effect_check=effect_check,
                    attempt_record=attempt_record, proc=proc,
                )
            raise _rebind_hold('record_unverified', 'The protected role binding is from a different boot.')
        if role == 'lead':
            observed = lead_observation(observed)
        elif observed is None:
            observed = standing_role_process(record, proc=proc)
        if not observed:
            if record['state'] == 'retired' and not boot_only and not preview:
                return _reconcile_retired_absent(
                    records, adapter, record, boot=boot, effect_check=effect_check,
                    attempt_record=attempt_record, proc=proc,
                )
            raise _rebind_hold('process_unverified', 'No live OS provider proves this standing role.')
        handle = observed['handle']
        handle = handle if HANDLE.fullmatch(str(handle)) else record.get('terminal')
        shown = _local_role_call(adapter, 'terminal', 'show', '--terminal', handle) if handle else {}
        pane = _native_field(shown, 'terminal')
        pane = pane if (isinstance(pane, dict) and pane.get('handle') == handle
                        and pane.get('executionHostId') == 'local'
                        and pane.get('worktreePath') == record['worktree']) else {}
        runtime = _reply_runtime(shown)
        if expected_runtime is not None and runtime != expected_runtime:
            raise _rebind_hold('runtime_changed', 'The accepted runtime changed before role publication.')
        fence = _pending_fence(attempt_record) if attempt_record else None
        if fence and (runtime != fence['runtime'] or boot != fence['boot_id']
                      or pane.get('incarnationId') != fence['incarnation'] or pane.get('ptyId') != fence['pty']
                      or pane.get('handle') != fence['terminal'] or pane.get('connected') is not True
                      or pane.get('orphaned') is not False or observed.get('pane_key') != fence['pane_key']
                      or f"{pane.get('tabId')}:{pane.get('leafId')}" != fence['pane_key']):
            raise _rebind_hold('attempt_changed', 'Orca did not confirm the original launch attempt and pane.')
        run = record['run']
        reply = _local_role_call(adapter, 'orchestration', 'run-show', '--id', run)
        run_row = _native_field(reply, 'run')
        binding = _role_run_binding(run_row, run)
        attempt = _RoleLaunch(records, role, project, attempt_record or record, effect_check)
        # The bounded owner observer may start a native unit. Finish that census before the store lock.
        latest = lead_observation() if role == 'lead' else None
        repair = ((repair_process or preview) and not attempt_record and not boot_only and record['state'] == 'running'
                  and _missing_process(record)
                  and runtime == record.get('orca_runtime') and _exact_role_pane(pane, record))
        if repair_only:
            provider = process_stat(observed['process']['pid'], proc=proc, include_session=True)
            service = orca_service_group_before(time.monotonic() + 5)
            if (not repair or not observed.get('argv') or record.get('pane_key') not in (None, observed['pane_key'])
                    or pane.get('agentIdentity') not in (None, '', record['effective_route']['agent'])
                    or not service or provider['group'] <= 0 or provider['group'] != provider['foreground']
                    or not in_orca_service(provider['pid'], service[1], proc=proc)):
                raise _rebind_hold('pane_unverified', 'The recorded role pane changed before repair.')
            _rebind_provider_route(adapter, runtime, pane, observed['argv'], observed['process'], record, record['effective_route'])
        if repair:
            if binding and binding[0] == handle and (type(record.get('run_generation')) is not int
                                                     or binding[1] != record['run_generation']):
                raise _rebind_hold('process_unverified', 'The live provider process has a different Run generation.')
            proof = _role_proof(adapter, record, observed, shown, reply)
            if 'unproved' in proof:
                return dict(result(code='reconciled_live', native_state='live', message=proof['unproved']['message']), **proof)
        with contextlib.nullcontext() if preview else attempt.guard():
            _check_role_process(record, observed, proc=proc)
            if (role == 'lead' and latest != observed) or st.boot_id() != boot:
                raise _rebind_hold('process_unverified', 'The standing-role process changed during reconciliation.')
            if not runtime or runtime != _reply_runtime(reply):
                binding = None
            warnings = role_layout_warnings(record, dict(observed, handle=handle), pane,
                                            binding[0] if binding else None, generation=binding[1] if binding else None,
                                            run_pane_key=run_row.get('coordinator_pane_key') if binding else None)
            same = repair or (record.get('terminal') == handle and record.get('provider_process') == observed['process'])

            def adopt(row):
                if repair:
                    row['provider_process'] = observed['process']
                    return
                now = time.time()
                before = runtime_binding(row)
                incarnation = pane.get('incarnationId') if runtime else None
                if not incarnation and same and runtime == row.get('orca_runtime'):
                    incarnation = row.get('incarnation')
                elif incarnation and row.get('incarnation') and (row.get('terminal'), row.get('orca_runtime')) == (
                        handle, runtime):
                    incarnation = row['incarnation']  # A terminal replaced in one runtime is a gap, never adopted.
                if attempt_record is not None:
                    row.update(status_nonce=record['status_nonce'], pending=None, session_reuse=record['session_reuse'],
                               provider_session=record['provider_session'],
                               requested_provider_session=record['requested_provider_session'],
                               requested_route=record['requested_route'], effective_route=record['effective_route'])
                row.update(state='running', boot_id=boot, terminal=handle, incarnation=incarnation,
                           pane_key=observed['pane_key'] or (row.get('pane_key') if same else None),
                           provider_process=observed['process'],
                           orca_runtime=runtime or (row.get('orca_runtime') if same else None))
                if binding and binding[0] == handle and _usable_role_run_generation(record, binding[1]):
                    row['run_generation'] = binding[1]
                if same and attempt_record is None and before == runtime_binding(row):
                    return
                if not same:
                    row.pop('orca_session_id', None)
                row.pop('exit_proof', None)
                row.update(route_observation=now, session_observation={
                    'id': row['provider_session'], 'source': 'provider_process',
                    'terminal': handle, 'incarnation': incarnation,
                })
                history = row.setdefault('runtime_history', [])
                predecessor = 'prior' if before['provider_process'] and before['provider_process'] != observed['process'] else 'previous'
                history.append({'kind': 'rebind', 'reason': 'retained_provider_session', 'observed_at': now,
                                predecessor: before, 'current': runtime_binding(row),
                                **({'pending_attempt': record['status_nonce']} if attempt_record is not None else {})})
                del history[:-16]

            if preview:
                updated = copy.deepcopy(record)
                adopt(updated)
                return result(code='preview', native_state='live') | {'changes': [
                    {'field': field, 'old': record.get(field), 'new': updated.get(field)}
                    for field in RECONCILE_FIELDS if record.get(field) != updated.get(field)],
                    'run_returned': bool(binding and binding[0] != handle)}
            updated = records.change_locked(role, project, adopt)
        return dict(_result('reconcile', role, project, updated, native_state='live',
                            code='reconciled_live' if same else 'reconciled_rebound'), warnings=warnings,
                    **(proof if repair_only else _role_proof(adapter, updated, observed, shown, reply)))
    except RoleProblem as error:
        if error.refused:
            if attempt_record:
                raise  # Pending settlement and in-place publication handle RoleProblem directly.
            return dict(result(outcome=error.outcome, code=error.code, message=error.message), fenced=error.code)
        outcome, code, message = error.outcome, error.code, error.message
    except (OSError, ValueError, st.StoreError):
        outcome, code, message = ('held', 'rebind_record_unavailable',
                                  'The protected role binding could not be read or written.')
    return dict(result(outcome=outcome, code=code, message=message), **_unproved(code, message))


def _exec_adopted_role(argv, env):
    import om_send_guard

    uid, gid = c.uidgid()
    os.initgroups(c.OWNER, gid)
    os.setgid(gid)
    os.setuid(uid)
    os.execve(argv[0], argv, om_send_guard.seat_env(env))


def _adopt_this_tab(records, adapter, role, project, *, proc=pathlib.Path('/proc')):
    """Bind the owner's current local tab to the existing role, resuming an idle tab in place."""
    from om_admin_fam_pod import _reply_runtime

    caller, env = _adoption_caller(proc)
    handle = env['ORCA_TERMINAL_HANDLE']
    place = placement(role, project)
    if os.getcwd() != place['worktree']:
        raise _rebind_hold('caller_unverified', 'Run this from the role worktree in the tab to adopt.')
    argv = None
    with st.admission_lock(records.store):
        record = records.get_locked(role, project, strict=True)
        if problem := _director_branch_problem(role, place, record):
            raise RoleProblem('held', *problem)
        route = _route(record.get('effective_route')) if record else None
        if (not record or record['state'] not in ('running', 'parked') or record.get('host') != 'local'
                or any(record.get(key) != place[key] for key in ('worktree', 'branch'))
                or any(record.get(key) is not None for key in ('pending', 'retire_close', 'session_conflict'))
                or not RUN.fullmatch(str(record.get('run'))) or not NONCE_RE.fullmatch(str(record.get('status_nonce')))
                or not SESSION.fullmatch(str(record.get('provider_session')))
                or record.get('requested_provider_session') not in (None, record['provider_session'])
                or route is None or route['agent'] not in ('claude', 'codex') or record.get('requested_route') != route):
            raise _rebind_hold('record_unverified', 'The role lacks a settled retained session and route.')
        observed = standing_role_process(record, tty=caller['tty'], proc=proc)
        process = observed['process'] if observed else None
        session, run = record['provider_session'], record['run']
        if process is None:
            if not _retained_session_file(session, place, route):
                raise _rebind_hold('session_unavailable', 'The retained session file could not be reopened.')
            draft = _role_launch_record('bring-back', record, place, route, session, record['status_nonce'])
            projection = provider_launch_projection(draft)
            env = {**env, **c.env_values(), **role_browser_env(role)}
            env[ROLE_LAUNCH_NONCE] = draft['status_nonce']
            for name in (*projection['remove_env'], 'OM_OWNER_SESSION'):
                env.pop(name, None)
            argv = provider_argv(draft)
            if route['agent'] == 'codex':
                from om_coordinator_launch import Refused, codex_runtime_paths

                try:
                    _, binary = codex_runtime_paths(argv[0])
                except Refused:
                    raise _rebind_hold('launch_unverified', 'The installed Codex executable could not be verified.') from None
                argv[0] = str(binary)
            own = process_stat(os.getpid(), proc=proc)
            process = {'pid': own['pid'], 'start_ticks': own['start_ticks']}

        shown = _local_role_call(adapter, 'terminal', 'show', '--terminal', handle)
        pane = _native_field(shown, 'terminal')
        pane = pane if (isinstance(pane, dict) and pane.get('handle') == handle
                        and pane.get('executionHostId') == 'local' and pane.get('worktreePath') == place['worktree']) else {}
        runtime = _reply_runtime(shown)
        incarnation = pane.get('incarnationId')
        incarnation = incarnation if runtime and isinstance(incarnation, str) and incarnation else None
        pane_key = env.get('ORCA_PANE_KEY')
        if not pane_key:
            tab, leaf = pane.get('tabId'), pane.get('leafId')
            if isinstance(tab, str) and tab and isinstance(leaf, str) and leaf:
                pane_key = tab + ':' + leaf

        if standing_role_process(record, tty=caller['tty'], proc=proc) != observed:
            raise _rebind_hold('process_unverified', 'The role process changed while adopting this tab.')
        reply = _local_role_call(adapter, 'orchestration', 'run-show', '--id', run)
        run_row = _native_field(reply, 'run')
        binding = _role_run_binding(run_row, run) if runtime and _reply_runtime(reply) == runtime else None
        current_run = binding is not None and binding[0] == handle
        run_pane_key = run_row.get('coordinator_pane_key') if (binding and isinstance(run_row, dict)) else None
        run_use_uncertain = None
        if runtime and incarnation and pane_key and not current_run:
            def _check_adopt_process():
                if standing_role_process(record, tty=caller['tty'], proc=proc) != observed:
                    raise _rebind_hold('process_unverified', 'The role process changed while adopting this tab.')

            @contextlib.contextmanager
            def _adopt_run_guard():
                _check_adopt_process()
                yield

            try:
                seat = RunSeat(handle, incarnation, pane_key, place['worktree'], runtime)
                rebound_gen = reassociate_run(
                    adapter, seat, run,
                    former=[record, *_former_terminals(record)],
                    generation=record.get('run_generation'),
                    guard=_adopt_run_guard,
                    post_check=_check_adopt_process,
                )
                binding = (handle, rebound_gen)
                run_pane_key = pane_key
                current_run = True
            except RoleProblem as err:
                if err.outcome == 'unknown':
                    run_use_uncertain = err.message
                    logging.getLogger(__name__).warning('%s/%s: %s', role, project, err.message)
        if standing_role_process(record, tty=caller['tty'], proc=proc) != observed:
            raise _rebind_hold('process_unverified', 'The role process changed while adopting this tab.')
        if run_use_uncertain is None:
            role_layout_warnings(record, {'handle': handle, 'pane_key': pane_key}, pane,
                                 binding[0] if binding else None, generation=binding[1] if binding else None,
                                 run_pane_key=run_pane_key)

        def adopt(row):
            previous = runtime_binding(row)
            now = time.time()
            row.update(state='running', terminal=handle, pane_key=pane_key, incarnation=incarnation,
                       orca_runtime=runtime, boot_id=st.boot_id(), provider_process=process, route_observation=now,
                       session_observation={'id': session, 'source': 'provider_process',
                                            'terminal': handle, 'incarnation': incarnation})
            if current_run and _usable_role_run_generation(record, binding[1]):
                row['run_generation'] = binding[1]
            if argv is not None:
                row['session_reuse'] = draft['session_reuse']
                row.pop('lead_mail_hook_missing', None)
            if previous['terminal'] != handle or previous['incarnation'] != incarnation:
                row.pop('orca_session_id', None)
            row.pop('exit_proof', None)
            history = row.setdefault('runtime_history', [])
            history.append({'kind': 'adopt-this-tab', 'authority': 'owner sudo', 'observed_at': now,
                            'previous': previous, 'current': runtime_binding(row)})
            del history[:-16]

        updated = records.change_locked(role, project, adopt)
    print(f'{role}/{project}: adopted this tab (owner sudo).', flush=True)
    if argv is not None:
        argv += _lead_trust_args(draft)
        _exec_adopted_role(argv, env)
    return updated


def _operator_closed_check(row, shown, *, proc=pathlib.Path('/proc')) -> tuple[dict | None, str | None]:
    """Prove a standing role's hand-closed tab and conversation gone, or return the specific hold reason (#1370)."""
    from om_admin_fam_pod import _reply_runtime

    runtime = row.get('orca_runtime')
    handle = row.get('terminal')
    pane = _native_field(shown, 'terminal') if isinstance(shown, dict) else None
    if not runtime or _reply_runtime(shown) != runtime or not _is_operator_close_pane(pane, handle):
        return None, None
    reason = operator_closed_reason(
        pane, handle, incarnation=row.get('incarnation'), pane_key=row.get('pane_key'),
        session=row.get('provider_session'), worktree=row.get('worktree'), proc=proc,
    )
    if reason is not None:
        return None, reason
    if not _prove_session_absent(row, proc=proc):
        recorded = row.get('provider_process')
        if isinstance(recorded, dict) and isinstance(recorded.get('pid'), int):
            try:
                live = _rebind_live_process(recorded['pid'], proc=proc)
            except (OSError, ValueError, RecordError):
                return None, f"Recorded process {recorded['pid']} could not be read, so {handle} is not proved unused."
            if live is not None and live.get('start_ticks') == recorded.get('start_ticks'):
                return None, f"Recorded process {recorded['pid']} is still running for {handle}."
        return None, f'The previous role session for {handle} is not positively absent.'
    return ({'kind': 'terminal_operator_close', 'binding': runtime_binding(row),
             'readback': {'exit_cause': 'operator_close', 'provider_absent': True}}, None)


def _role_exit_proof(row, shown, closed=None):
    from om_admin_fam_pod import _reply_runtime

    pane = _native_field(shown, 'terminal')
    runtime = row.get('orca_runtime')
    if (not runtime or _reply_runtime(shown) != runtime or not _exact_role_pane(pane, row)
            or pane.get('orphaned') is True
            or not UUID_RE.fullmatch(str(row.get('boot_id'))) or row['boot_id'] != st.boot_id()):
        return None
    if _terminal_exit_kind(pane):
        kind = 'terminal_exited'
    elif (pane.get('connected') is True and _reply_runtime(closed) == runtime
          and _positive_role_close(closed, row['terminal'])):
        kind = 'terminal_close'
    else:
        return None
    return {'kind': kind, 'binding': runtime_binding(row)}


def _positive_role_close(reply, handle):
    close = _native_field(reply, 'close') if isinstance(reply, dict) else None
    return (isinstance(close, dict) and close.get('handle') == handle and close.get('ptyKilled') is True
            and close.get('ptyStopVerdict') is None and close.get('closeMode') in (None, 'pane'))


def _retire_disconnected_proof(row, binding, shown, *, uncertain):
    from om_admin_fam_pod import _reply_runtime

    runtime = binding['orca_runtime']
    pane = _native_field(shown, 'terminal')
    if (not runtime or _reply_runtime(shown) != runtime or not _exact_role_pane(pane, row)
            or pane.get('connected') is not False or pane.get('writable') is True
            or pane.get('orphaned') is not False):
        return None
    cause = pane.get('exitCause')
    operator_close = uncertain and isinstance(cause, dict) and cause.get('kind') == 'operator_close'
    if not operator_close and pane.get('writable') is not False:
        return None
    if not _prove_session_absent(row):
        return None
    if operator_close:
        return {'kind': 'terminal_operator_close', 'binding': binding,
                'readback': {'exit_cause': 'operator_close', 'provider_absent': True}}
    return {
        'kind': 'terminal_disconnected_no_owner',
        'binding': binding,
        'readback': {'connected': False, 'writable': False, 'provider_absent': True},
    }


def _switch_exit(adapter, row, runtime, remember, *, guard=None):
    from om_admin_fam_pod import _reply_runtime

    handle = row.get('terminal')
    if not isinstance(handle, str) or not HANDLE.fullmatch(handle):
        raise RoleProblem('held', 'switch_pane_unverified', 'The outgoing role has no exact terminal handle.')
    boot = row.get('boot_id')
    if isinstance(boot, str) and UUID_RE.fullmatch(boot) and boot != st.boot_id():
        rows, _ = _rebind_inventory(adapter, runtime)
        if handle not in rows:
            return {'kind': 'changed_boot', 'boot_id': boot}
        raise RoleProblem('held', 'switch_pane_unverified', 'The outgoing handle is still present on the new boot.')
    words = ('terminal', 'show', '--terminal', handle)
    shown = _local_role_call(adapter, *words)
    pane = _native_field(shown, 'terminal')
    if (runtime != row.get('orca_runtime') or _reply_runtime(shown) != runtime
            or not _exact_role_pane(pane, row)):
        raise RoleProblem('held', 'switch_pane_unverified', 'Orca did not prove the exact outgoing role pane.')
    if exit_kind := _terminal_exit_kind(pane):
        return {'kind': 'terminal_exited', 'exit_kind': exit_kind, 'runtime': runtime}
    if pane.get('connected') is not True:
        raise RoleProblem('held', 'switch_exit_unverified', 'Orca did not prove that the outgoing terminal exited.')

    reply = _local_role_call(adapter, 'terminal', 'close', '--terminal', handle, write=True, guard=guard)
    if reply.get('ok') is False:
        if reply.get('code') == 'terminal_stop_live':
            raise RoleProblem('held', 'terminal_still_live', 'Orca reported the role terminal still live after close.')
        if reply.get('code') in ('invalid_argument', 'terminal_tab_pinned'):
            raise RoleProblem('held', 'terminal_close_refused', 'Orca refused to close the recorded role terminal.')
    if _reply_runtime(reply) != runtime or not _positive_role_close(reply, handle):
        raise RoleProblem('unknown', 'terminal_close_unverified', 'Orca did not confirm closing the exact role terminal.')
    remember(close={'handle': handle, 'runtime': runtime, 'ptyKilled': True})
    try:
        rows, _ = _rebind_inventory(adapter, runtime)
    except RoleProblem:
        rows = None
    if rows is None or handle in rows:
        raise RoleProblem('unknown', 'switch_exit_unverified', 'Orca did not read back the outgoing pane as gone after close.')
    return {'kind': 'terminal_close', 'runtime': runtime, 'handle': handle}


def _saved_role_exit(record):
    """The exit proof saved for exactly this binding by a park, retirement or cleared switch."""
    proof = record.get('exit_proof')
    return (isinstance(proof, dict) and proof.get('binding') == runtime_binding(record)
            and (proof.get('kind') in ('terminal_close', 'terminal_exited', 'terminal_operator_close')
                 or _valid_stale_absent_proof(proof, record, st.boot_id())))


def _role_workspace_empty(adapter, runtime, worktree):
    panes, tabs = _role_tabs(adapter, runtime, worktree)
    if panes or tabs:
        raise RoleProblem('held', 'switch_pane_unverified',
                          'A tab is still open in the reserved role workspace. Close it, then try again.')


def _absent_role_exit(adapter, record, runtime, *, proc=pathlib.Path('/proc')):
    """Prove a role's tab closed and its session gone when Orca no longer lists the tab. Return the exit kind.

    Orca keeps answering `terminal show` for a closed tab, disconnected and with its exit cause; after an Orca
    restart the handle is stale instead. Each refusal names the proof that is missing."""
    from om_admin_fam_pod import _reply_runtime

    handle = record.get('terminal')
    if not isinstance(handle, str) or not HANDLE.fullmatch(handle):
        raise RoleProblem('held', 'switch_pane_unverified', 'The outgoing role has no exact terminal handle.')
    shown = _local_role_call(adapter, 'terminal', 'show', '--terminal', handle)
    pane = _native_field(shown, 'terminal')
    cause = pane.get('exitCause') if isinstance(pane, dict) else None
    reason = None
    if _reply_runtime(shown) != runtime:
        kind = None
    elif _exact_role_exit(pane, record):
        kind = 'terminal_exited'
    elif (_exact_role_pane(pane, record) and pane.get('connected') is False and pane.get('writable') is not True
          and isinstance(cause, dict) and cause.get('kind') == 'operator_close'):
        kind = 'terminal_close'
    else:
        closed_reason = tab_closed_reason(
            shown, runtime, handle, incarnation=record.get('incarnation'), pane_key=record.get('pane_key'),
            session=record.get('provider_session'), worktree=record.get('worktree'), proc=proc,
        )
        if closed_reason is None:
            kind = 'terminal_stale' if shown.get('ok') is False else 'terminal_close'
        else:
            kind = None
            if _is_operator_close_pane(pane, handle):
                reason = closed_reason
    if kind is None:
        raise RoleProblem('held', 'switch_pane_unverified',
                          reason or 'Orca did not prove that the outgoing role tab is closed.')
    _role_workspace_empty(adapter, runtime, record['worktree'])
    if not _prove_session_absent(record, proc=proc):
        raise RoleProblem('held', 'switch_exit_unverified',
                          'The outgoing role session may still be running, or its absence could not be proved.')
    return kind


# A create waits up to 90 seconds for its reply: 30 for the call and 60 until its owner unit is collected
# (`OWNER_UNIT_COLLECTION_SECONDS`). A request sent earlier than this has landed or never will.
ROLE_CREATE_SETTLE_SECONDS = 120
CREATE_MAY_LAND = 'Orca may still be opening the new tab. Run reconcile again in two minutes.'


def _create_settled(sent):
    return isinstance(sent, (int, float)) and time.time() - sent > ROLE_CREATE_SETTLE_SECONDS


def _first_launch_hold(why):
    return RoleProblem('held', 'role_launch_pending', 'The first launch stays pending. ' + why)


def _prove_first_launch_gone(adapter, record, place, runtime, *, proc=pathlib.Path('/proc')):
    """Prove that a first launch without a Run request left no tab and no session on the same Orca runtime (#1343).

    These are the proofs of a failed switch. The launch saves its attempt directly before it sends the create, and any
    later write only makes the wait longer, so the record's last write stands for that moment. Raises what is missing."""
    hold, pending = _first_launch_hold, record['pending']
    session, attempt, receipt = pending.get('provider_session'), pending.get('attempt'), pending.get('pane')
    route = _route(pending.get('route'))
    if (not NONCE_RE.fullmatch(str(attempt)) or not SESSION.fullmatch(str(session)) or route is None
            or pending.get('boot_id') != st.boot_id() or receipt is not None and (
                not isinstance(receipt, dict) or receipt.get('worktree') != place['worktree']
                or receipt.get('orca_runtime') != runtime)):
        raise hold('Its saved attempt does not match the role record.')
    if not _create_settled(record.get('updated_at')):
        raise hold(CREATE_MAY_LAND)
    attempted = dict(place, host='local', terminal=(receipt or {}).get('terminal'),
                     incarnation=(receipt or {}).get('incarnation'), boot_id=pending['boot_id'], effective_route=route,
                     provider_session=session, requested_provider_session=session)
    for _ in range(2):  # A create that Orca was still finishing would show up between the two reads.
        try:
            if receipt is not None:
                _absent_role_exit(adapter, attempted, runtime, proc=proc)
            else:
                _role_workspace_empty(adapter, runtime, place['worktree'])
        except RoleProblem as problem:
            raise hold(problem.message) from None
        if not _prove_session_absent(attempted, proc=proc, require_pane=receipt is not None, launch_nonce=attempt):
            raise hold('The session it was starting may still be running, or its absence could not be proved.')


def _clear_failed_start(records, adapter, record, place, *, effect_check=None, proc=pathlib.Path('/proc')):
    """Settle a failed switch, or a start whose new tab Orca never confirmed, on the same Orca runtime (#1287, #1304).

    It starts nothing. A switch leaves the role parked with its exit proof, so the next switch can go straight to the
    new route. Any other start leaves the role as it was before, so it or the recovery can simply start again. Without
    the complete proof the attempt stays pending. Returns None when this is not such an attempt; one that saved its
    new tab stays pending until the next Orca start, unless it can be finished or taken over."""
    pending = record.get('pending')
    if (not isinstance(pending, dict) or pending.get('kind') != 'role_launch'
            or pending.get('action') not in ('switch', 'start', 'resume', 'bring-back', 'reestablish', 'restart')
            or (pending['action'] != 'switch' and pending.get('pane') is not None)
            or pending.get('first_launch') is True or record.get('retire_close') is not None
            or not isinstance(pending.get('previous'), dict) or not isinstance(pending.get('runtime'), str)):
        return None
    rows, runtime = _rebind_inventory(adapter)
    if runtime != pending['runtime']:
        return None  # The ordinary settlement handles an attempt whose Orca runtime is gone.

    switch = pending['action'] in ('switch', 'restart')
    # The attempt ran on this Orca, so on this boot. Only the seat it wanted to replace can be from an earlier one.
    prior_boot = _earlier_boot(record)

    def hold(why):
        return RoleProblem('held', 'role_launch_pending', f"The failed {pending['action']} stays pending. " + why)

    session, attempt = pending.get('provider_session'), pending.get('attempt')
    route = _route(pending.get('route'))
    if (pending['previous'] != runtime_binding(record) or pending.get('run') != record.get('run')
            or not NONCE_RE.fullmatch(str(attempt)) or not SESSION.fullmatch(str(session)) or route is None
            or (record.get('boot_id') != st.boot_id() and not prior_boot)):
        raise hold('Its saved attempt does not match the role record.')
    if record['terminal'] in rows:
        raise hold('Orca still lists the outgoing role tab.')
    sent = pending.get('create_sent')
    if sent is not None and pending.get('pane') is None and not _create_settled(sent):
        raise hold(CREATE_MAY_LAND)

    def prove():
        try:
            if prior_boot:  # The reboot ended the old process. Nothing may run its session again.
                kind = None
                _role_workspace_empty(adapter, runtime, record['worktree'])
                if not _prove_session_absent(dict(record, boot_id=st.boot_id(), provider_process=None), proc=proc):
                    raise RoleProblem('held', 'switch_exit_unverified', 'The role session may be running again.')
            else:
                kind = _absent_role_exit(adapter, record, runtime, proc=proc)
        except RoleProblem as problem:
            raise hold(problem.message) from None
        receipt = pending.get('pane') if isinstance(pending.get('pane'), dict) else {}
        attempted = dict(place, host='local', terminal=receipt.get('terminal'), incarnation=receipt.get('incarnation'),
                         boot_id=st.boot_id(), effective_route=route, provider_session=session,
                         requested_provider_session=session)
        if not _prove_session_absent(attempted, proc=proc, require_pane=bool(receipt), launch_nonce=attempt):
            raise hold('The session it was starting may still be running, or its absence could not be proved.')
        shown, _ = _rebind_read(adapter, 'orchestration', 'run-show', '--id', record['run'], runtime=runtime)
        binding = _role_run_binding(shown.get('run'), record['run'])
        # The old tab may still be named as the holder: it is proved closed above.
        if binding is None or binding[0] not in (None, None if switch and not prior_boot else record['terminal']) or not _usable_role_run_generation(record, binding[1]):
            raise hold('Another seat holds the Run, or Orca did not prove that nobody does.')
        return kind, binding

    proved = prove()
    if prove() != proved:  # A create that Orca was still finishing would show up between the two reads.
        raise hold('The role workspace or its Run changed during the check.')
    kind, binding = proved
    exit_proof = record.get('exit_proof')
    if kind == 'terminal_stale':
        shown = _local_role_call(adapter, 'terminal', 'show', '--terminal', record['terminal'])
        exit_proof = _retire_stale_absence_proof(adapter, record, runtime_binding(record), shown, proc=proc)
        if exit_proof is None:
            raise hold('Orca did not prove that the outgoing role tab is closed.')
    elif kind is not None:
        exit_proof = {'kind': kind, 'binding': runtime_binding(record)}

    code = 'failed_switch_cleared' if switch else 'failed_start_cleared'

    def clear(row):
        if row != record:
            raise _rebind_hold('record_changed', 'The role record changed while clearing the failed start.')
        row['pending'] = None
        if exit_proof is not None:
            row['exit_proof'] = exit_proof
        if switch:
            row['state'] = 'parked'
        history = row.setdefault('runtime_history', [])
        history.append({'kind': 'pending_abandoned', 'reason': code, 'observed_at': time.time(),
                        'pending_action': pending['action'], 'pending_attempt': attempt, 'pending_runtime': runtime,
                        'live_runtime': runtime, 'run_generation': binding[1],
                        **({'pending_terminal': pending['pane']['terminal']} if pending.get('pane') else {})})
        del history[:-16]

    role, project = place['role'], place['project']
    if effect_check:
        with _RoleLaunch(records, role, project, record, effect_check).guard():
            updated = records.change_locked(role, project, clear)
    else:
        updated = records.change(role, project, clear)
    return _result('reconcile', role, project, updated, code=code, native_state='absent',
                   message=f"The failed {pending['action']} is cleared and nothing was started. Run "
                           + ('the switch or a bring-back next.' if switch else f"the {pending['action']} again."))


def _bring_back_session(record, place, route, *, allow_running_shell: bool = False):
    session = record.get('provider_session') if record else None
    allowed_states = ('parked', 'retired', 'running') if allow_running_shell else ('parked', 'retired')
    if (not record or record['state'] not in allowed_states or record.get('host') != 'local'
            or any(record.get(key) != place[key] for key in ('worktree', 'branch'))
            or any(record.get(key) is not None for key in ('retire_close', 'session_conflict'))
            or not HANDLE.fullmatch(str(record.get('terminal')))
            or not isinstance(record.get('incarnation'), str) or not record['incarnation']
            or route['agent'] not in ('claude', 'codex') or record.get('requested_route') != route
            or record.get('effective_route') != route or not isinstance(session, str) or not SESSION.fullmatch(session)
            or record.get('requested_provider_session') not in (None, session)):
        raise RoleProblem('held', 'retained_binding_unproved', 'Bring-back needs a parked or retired role with an exact retained session and route.')
    obs = record.get('session_observation')
    if obs is not None:
        source = {'claude': 'claude-statusline', 'codex': 'codex-footer'}[route['agent']]
        # An earlier bring-back may have left the terminal the role had before. Its own history proves that one too.
        own = [(row.get('terminal'), row.get('incarnation')) for row in (record, *_former_terminals(record))]
        mismatch = None
        if not isinstance(obs, dict):
            mismatch = 'session_observation is malformed'
        elif obs.get('id') != session:
            mismatch = f"session_observation names session {obs.get('id')!r} instead of {session!r}"
        elif (obs.get('terminal'), obs.get('incarnation')) not in own:
            mismatch = (f"session_observation names terminal {obs.get('terminal')!r} / "
                        f"incarnation {obs.get('incarnation')!r} not in this role's history")
        elif obs.get('source') != 'provider_process' and (
                obs.get('source') != source or obs.get('agent') != route['agent']
                or obs.get('orca_runtime') != record.get('orca_runtime')):
            mismatch = (f"session_observation source/agent/runtime ({obs.get('source')!r}, "
                        f"{obs.get('agent')!r}, {obs.get('orca_runtime')!r}) does not match the role")
        if mismatch is not None:
            cmd = (f"omctl tasks roles lead {place['project']} reconcile apply"
                   if place.get('role') == 'lead' and place.get('project')
                   else 'omctl tasks roles director reconcile apply')
            raise RoleProblem('held', 'retained_binding_unproved',
                              f'The retained session observation does not match the role ({mismatch}). '
                              f'Close any exited tab, run `{cmd}` to verify the live seat, or start a fresh seat from SSH.')
    if _retained_session_file(session, place, route):
        return session
    raise RoleProblem('held', 'retained_session_unproved', 'The exact retained provider session file is unavailable.')


def _retained_session_file(session, place, route):
    """The one trusted session file of this seat, or False."""
    from om_orca_proc import Hold, session_file

    if route['agent'] == 'claude':
        directory = re.sub(r'[^A-Za-z0-9]', '-', place['worktree'])
        paths = [c.HOME / '.local/state/claude/projects' / directory / (session + '.jsonl')]
    else:
        paths = list(CODEX_SESSIONS.glob('*/*/*/rollout-*-' + session + '.jsonl'))
    if len(paths) != 1:
        return False
    try:
        return session_file({'agent': route['agent'], 'session': session, 'session_file': str(paths[0])},
                            home=c.HOME) and paths[0]
    except Hold:
        return False


def _bring_back_exit(adapter, *, runtime, record, pane, exit_proof=None, vanished_exit=False):
    old_boot, current_boot = record.get('boot_id'), st.boot_id()
    reason = RoleProblem('held', 'retained_exit_unproved', 'The prior pane or provider exit cannot be proved.')
    if not UUID_RE.fullmatch(str(old_boot)) or not UUID_RE.fullmatch(current_boot):
        raise reason
    if old_boot != current_boot:
        if pane is None:
            return
        raise reason
    saved_exit = _saved_role_exit(record)
    pending_close = _valid_pending_close_exit(exit_proof, record, runtime)
    if record.get('provider_process') is not None:
        # A repaired seat can have a PID without an observation. A listed pane must still prove exit below.
        if not _rebind_prior_exited(record):
            raise reason
        if pane is None and record.get('session_observation'):
            return
    if pane is None and (saved_exit or pending_close or vanished_exit):
        return
    if pane is not None and runtime == record.get('orca_runtime'):
        shown, _ = _rebind_read(adapter, 'terminal', 'show', '--terminal', record['terminal'], runtime=runtime)
        old = shown.get('terminal')
        if _exact_role_exit(old, record) and old.get('orphaned') is False:
            return
    raise reason


def _brought_back_provider(adapter, runtime, existing, draft, route, *, exit_proof=None, vanished_exit=False,
                           _rows_out=None):
    rows, _ = _rebind_inventory(adapter, runtime)
    if _rows_out is not None:
        _rows_out.append(rows)
    old = rows.get(existing['terminal'])
    if old is not None and (not _exact_role_pane(old, existing) or old['connected']):
        raise _rebind_hold('old_pane_unverified', 'The prior role pane changed or is still live.')
    _bring_back_exit(adapter, runtime=runtime, record=existing, pane=old, exit_proof=exit_proof,
                     vanished_exit=vanished_exit)
    pane = _rebind_pane(rows, existing)
    if not _exact_role_pane(pane, draft) or pane['agentIdentity'] != route['agent']:
        raise _rebind_hold('pane_unverified', 'Orca did not prove the resumed provider pane.')
    instance = _rebind_endpoint(adapter, runtime, pane, draft['branch'], pane_key=pane['tabId'] + ':' + pane['leafId'])
    process, argv = _reopened_provider(pane, role=draft['role'])
    _rebind_provider_route(adapter, runtime, pane, argv, process, draft, route, resumed=True)
    return pane, instance, process


def _reconcile_bring_back(records, adapter, existing, place, *, allow_run_use, effect_check=None):
    from om_hermes_broker import Refusal as BrokerRefusal
    from om_peer import Refusal as PeerRefusal

    role, project = place['role'], place['project']
    pending = existing['pending']
    receipt = pending.get('pane')
    route = _route(existing.get('effective_route'))
    session = existing.get('provider_session')
    generation = pending.get('run_generation')
    try:
        if (existing['state'] != 'starting' or existing.get('retire_close') or existing.get('session_conflict')
                or pending.get('previous') != runtime_binding(existing)
                or any(existing.get(key) != place[key] for key in ('worktree', 'branch'))
                or existing.get('host') != 'local' or pending.get('boot_id') != st.boot_id()
                or not NONCE_RE.fullmatch(str(pending.get('attempt'))) or not isinstance(receipt, dict)
                or not HANDLE.fullmatch(str(receipt.get('terminal'))) or receipt.get('worktree') != place['worktree']
                or not pending.get('runtime') or receipt.get('orca_runtime') != pending.get('runtime')
                or not RUN.fullmatch(str(pending.get('run'))) or pending['run'] != existing.get('run')
                or not _usable_role_run_generation(existing, generation)
                or route is None or route['agent'] not in ('claude', 'codex')
                or route != existing.get('requested_route') or route != pending.get('route')
                or not SESSION.fullmatch(str(session)) or existing.get('requested_provider_session') not in (None, session)):
            raise _rebind_hold('pending_unverified', 'The pending bring-back has no exact saved pane and launch binding.')
        draft = _role_launch_record('bring-back', existing, place, route, session, pending['attempt'])
        draft.update(terminal=receipt['terminal'], incarnation=receipt.get('incarnation'),
                     orca_runtime=receipt['orca_runtime'], run=pending['run'])
        saved = _complete_bring_back(_RoleLaunch(records, role, project, existing, effect_check), adapter, existing, draft,
                                     allow_run_use=allow_run_use, vanished_exit=pending.get('vanished_exit') is True,
                                     publish_action=pending.get('action', 'bring-back'))
    except RoleProblem as problem:
        return _result('reconcile', role, project, existing, outcome=problem.outcome,
                       code=problem.code, message=problem.message)
    except (BrokerRefusal, PeerRefusal):
        return _result('reconcile', role, project, existing, outcome='held', code='rebind_native_unavailable',
                       message='Orca did not answer the local read.')
    except (OSError, ValueError, st.StoreError):
        return _result('reconcile', role, project, existing, outcome='held', code='rebind_record_unavailable',
                       message='The protected role binding could not be read or written.')
    return _result('reconcile', role, project, saved, code='reconciled_rebound', native_state='live')


def _reconcile_pending_director(records, adapter, existing, place, effect_check):
    """Settle a retired Director's exact replacement without another pane creation."""
    pending = existing['pending']
    receipt = pending.get('pane')
    prior = runtime_binding(existing)
    exit_proof = existing.get('exit_proof')
    runtime = pending.get('runtime')
    generation = pending.get('run_generation')
    run_id = pending.get('run')
    nonce = pending.get('attempt')
    route = admitted_route(existing)
    try:
        if (existing['state'] not in ('retired', 'starting') or existing.get('retire_close')
                or existing.get('session_conflict') or pending.get('previous') != prior
                or not isinstance(exit_proof, dict) or exit_proof.get('kind') != 'terminal_operator_close'
                or exit_proof.get('binding') != prior
                or exit_proof.get('readback') != {'exit_cause': 'operator_close', 'provider_absent': True}
                or existing.get('host') != 'local' or existing.get('boot_id') != st.boot_id()
                or any(existing.get(key) != place[key] for key in ('worktree', 'branch'))
                or route['agent'] != 'claude' or _route(existing.get('requested_route')) != route
                or not NONCE_RE.fullmatch(str(nonce))
                or not isinstance(runtime, str) or not runtime or not isinstance(receipt, dict)
                or receipt.get('orca_runtime') != runtime or receipt.get('worktree') != place['worktree']
                or not HANDLE.fullmatch(str(receipt.get('terminal'))) or receipt['terminal'] == prior['terminal']
                or not RUN.fullmatch(str(run_id)) or run_id != prior['run']
                or type(generation) is not int or generation < 0
                or existing.get('run_generation', generation) != generation):
            raise _rebind_hold('pending_unverified', 'The pending Director launch lacks an exact retired binding.')

        def observe():
            rows, _ = _rebind_inventory(adapter, runtime)
            pane = _rebind_pane(rows, existing)
            if (not _exact_role_pane(pane, receipt) or pane['agentIdentity'] != 'claude'
                    or not _role_create_claims_match(receipt, pane)):
                raise _rebind_hold('pane_unverified', 'The live pane differs from the saved Director creation receipt.')
            pane_key = pane['tabId'] + ':' + pane['leafId']
            _rebind_endpoint(adapter, runtime, pane, place['branch'], pane_key=pane_key)
            process, argv = _reopened_provider(pane, role='director')
            session, options = _rebind_invocation('director', 'claude', argv)
            if options.get('--session-id') != session or session == prior['provider_session']:
                raise _rebind_hold('session_unavailable', 'The saved pane does not prove a fresh Director session.')
            draft = _role_launch_record('reestablish', existing, place, route, session, nonce)
            if argv[1:] not in _accepted_pending_director_argvs(draft):
                raise _rebind_hold('launch_unverified', 'The provider does not match the saved attempt and fenced launch.')
            _rebind_provider_route(adapter, runtime, pane, argv, process, draft, route)
            return pane, pane_key, process, session

        dispatched = pending.get('run_use') is True
        with _unsettled_role_effect() if dispatched else contextlib.nullcontext():
            observed = observe()
        pane, pane_key, process, session = observed
        expected = pane['handle'], generation + 1
        draft = _role_launch_record('reestablish', existing, place, route, session, nonce)
        draft.update(terminal=pane['handle'], incarnation=pane['incarnationId'], orca_runtime=runtime,
                     run=run_id, run_generation=expected[1], provider_process=process,
                     session_observation={'id': session, 'source': 'provider_process', 'terminal': pane['handle'],
                                          'incarnation': pane['incarnationId']})
        attempt = _RoleLaunch(records, 'director', place['project'], existing, effect_check)

        @contextlib.contextmanager
        def guard_bind():
            with attempt.guard():
                if observe() != observed:
                    raise _rebind_hold('pane_changed', 'The Director process or pane changed before Run use.')
                yield

        if not dispatched:
            snapshot = _retained_run(adapter, existing, runtime=runtime, replacement=draft)
            if snapshot[1] not in ((None, generation), (prior['terminal'], generation)):
                raise _rebind_hold('run_conflict', 'The retained Run changed since the Director launch began.')
            _bind_run(adapter, existing, draft, snapshot, attempt.remember_effect, guard=guard_bind,
                      dispatching=attempt.run_use_dispatched)
        with _unsettled_role_effect(), attempt.guard():
            if observe() != observed:
                raise _rebind_hold('pane_changed', 'The Director process or pane changed before publication.')
            _confirm_role_run(adapter, runtime, run_id, expected, pane_key)
            _publish_role_launch(attempt, existing, draft, 'reestablish')
    except RoleProblem as problem:
        return _result('reconcile', 'director', place['project'], existing, outcome=problem.outcome,
                       code=problem.code, message=problem.message)
    except (OSError, ValueError, st.StoreError):
        return _result('reconcile', 'director', place['project'], existing, outcome='held',
                       code='rebind_record_unavailable', message='The protected role binding could not be read or written.')
    return _result('reconcile', 'director', place['project'], attempt.saved,
                   code='reconciled_reestablish', native_state='live')


def _retire_role(records, adapter, role, project, row):
    if not row:
        return _result('retire', role, project, None, code='already_retired', native_state='absent')

    def blocked(outcome, code, message, state='unknown'):
        return _result('retire', role, project, row, outcome=outcome, code=code, message=message, native_state=state)

    def changed():
        return blocked('held', 'role_record_changed', 'The role record changed while retirement was in progress.')

    def change(mutate):
        nonlocal row
        matched = False

        def update(current):
            nonlocal matched
            if current == row:
                mutate(current)
                matched = True

        row = records.change(role, project, update)
        return matched

    binding = runtime_binding(row)
    handle = binding['terminal']
    prior_close = row.get('retire_close')
    if prior_close is not None:
        if (not isinstance(prior_close, dict) or prior_close.get('binding') != binding
                or not NONCE_RE.fullmatch(str(prior_close.get('attempt')))):
            return blocked('held', 'retire_close_binding_mismatch',
                           'The recorded retire_close marker does not match the current role binding.')
        uncertain = True
    else:
        uncertain = False
    state, shown = _retire_terminal_state(adapter, row)
    if handle is None:
        state = 'absent'
    proof = _role_exit_proof(row, shown)
    unverified = 'terminal_close_unverified'
    closed_reason = None
    if state == 'unknown':
        proof, closed_reason = _operator_closed_check(row, shown)
        if proof is not None:
            state = 'exited'
        else:
            proof = _retire_disconnected_proof(row, binding, shown, uncertain=uncertain)
            if proof is not None:
                state = 'exited'
    if state == 'absent' and uncertain:
        if (shown.get('ok') is False and shown.get('outage') is not True
                and shown.get('code') == 'terminal_handle_stale'):
            proof = _retire_stale_absence_proof(adapter, row, binding, shown)
        if proof is None:
            return blocked('unknown', unverified, 'Orca has no exit evidence for the prior close of this role terminal.')
    if state == 'unknown':
        if closed_reason:
            return blocked('held', 'terminal_state_unknown', closed_reason)
        return blocked('unknown', 'terminal_state_unknown', 'Orca could not verify the recorded role terminal.')

    if state == 'live':
        # Persist before dispatch so an interrupted close still requires proof. Give each attempt
        # its own marker so a concurrent attempt cannot have its uncertainty cleared by this one.
        attempt = {'binding': binding, 'attempt': uuid.uuid4().hex}
        if not change(lambda current: current.update(retire_close=attempt)):
            return changed()
        try:
            reply = adapter.orca('terminal', 'close', '--terminal', handle, write=True)
        except (OSError, subprocess.TimeoutExpired):
            reply = None
        code = (reply.get('code') if isinstance(reply, dict) and reply.get('ok') is False
                and reply.get('outage') is False else None)
        if code == 'terminal_stop_live':
            return blocked('held', 'terminal_still_live', 'Orca reported the role terminal still live after close.', 'live')
        # Only known pre-close refusals can clear a new marker. A runtime error can follow a close attempt.
        if code in ('invalid_argument', 'terminal_tab_pinned'):
            if not uncertain and not change(lambda current: current.pop('retire_close')):
                return changed()
            return blocked('held', 'terminal_close_refused', 'Orca refused to close the recorded role terminal.')
        if not _positive_role_close(reply, handle):
            return blocked('unknown', unverified, 'Orca did not confirm that it stopped the role terminal.')

        state, after = _retire_terminal_state(adapter, row)
        after_proof = None
        if state == 'unknown':
            after_proof, _ = _operator_closed_check(row, after)
            if after_proof is not None:
                state = 'exited'
        if state == 'live':
            return blocked('held', 'terminal_still_live', 'Orca still shows the recorded role terminal live after close.', state)
        if state not in ('absent', 'exited'):
            return blocked('unknown', unverified, 'Orca could not verify the role terminal exited after close.')
        proof = _role_exit_proof(row, shown, reply) or after_proof or _role_exit_proof(row, after)

    def finish(current):
        current.update(state='retired', pending=None)
        if current.get('retire_close') == row.get('retire_close'):
            current.pop('retire_close', None)
        if proof is not None:
            current['exit_proof'] = proof
        if handle and binding['incarnation']:
            history = current.setdefault('runtime_history', [])
            history.append({'prior': binding, 'kind': 'retire', 'observed_at': time.time(),
                            **({'exit': proof} if proof is not None else {})})
            del history[:-16]

    if not change(finish):
        return changed()
    # Publication of a new binding uses the same lock. Only the current-record check and
    # the retired worktree's single timed metadata write need to run under it.
    with st.admission_lock(records.store):
        current = records.get_locked(role, project)
        if current and current.get('state') == 'retired' and runtime_binding(current) == binding:
            _sidebar_best_effort(adapter, current, status='completed', comment='retired')
    return _result('retire', role, project, row, code='retired', native_state='absent')


def _parked_lead_run_problem(project: str, *, missing: bool) -> RoleProblem:
    if missing:
        cmd = f'sudo omctl tasks roles lead {project} reestablish apply --json'
        return RoleProblem(
            'held', 'run_not_found',
            f'The retained Run is gone (run_not_found). Run `{cmd}` to start a fresh '
            'session with a new Run (the old conversation is not continued).',
        )
    cmd = f'sudo omctl tasks roles lead {project} bring-back apply --json'
    return _rebind_hold(
        'operator_recovery_required',
        f'The retained Run still exists after the restart, but no restored tab was found. '
        f'Run `{cmd}` to bring the lead back on the retained Run.',
    )


def _diagnose_parked_lead_run(adapter, existing: dict, project: str, action: str, reply: dict, runtime: str | None,
                              *, require_inventory: bool = True, check_live: bool = False) -> None:
    if existing.get('role') != 'lead' or existing.get('state') != 'parked' or not runtime:
        return
    if reply.get('ok') is False and reply.get('code') == 'run_not_found':
        if require_inventory:
            rows, _ = _rebind_inventory(adapter, runtime)
            if existing['terminal'] in rows or any(row['worktreePath'] == existing['worktree'] for row in rows.values()):
                raise RoleProblem('held', 'run_not_found', 'The retained Run is gone. Inspect the tab in Orca.')
        raise _parked_lead_run_problem(project, missing=True)
    if check_live and action == 'resume' and reply.get('ok') is True:
        run_obj = _native_field(reply, 'run')
        binding = _role_run_binding(run_obj, existing['run'])
        if binding is None:
            raise RoleProblem('held', 'run_unverified',
                              _RETIRED_RUN_MESSAGE if _is_ended_run(run_obj)
                              else 'Orca did not prove an active Run, its holder and its generation.')
        if conflict := _foreign_run_holder(binding[0], existing['terminal']):
            raise RoleProblem('held', 'run_holder_unverified', conflict)
        raise _parked_lead_run_problem(project, missing=False)


def lifecycle(action: str, role: str, project: str | None = None, *, store=None, native=None,
              agent: str | None = None, model: str | None = None, effort: str | None = None,
              handoff: str | None = None, admin=None, source=None, rebind: bool = False,
              card_check=None, card_target=None, effect_check=None, operation_id=None,
              director_relaunch: bool = False, reassociate: bool = False, **_extra) -> dict:
    """Idempotent standing-role lifecycle (start, status, park, resume, reconcile, retire, reestablish, switch, bring-back).

    A reconcile gives a role that is back in its pane its retained Run back when the caller may write: it passes the
    `effect_check` of its operation, or `reassociate` for j3w1's own command. Otherwise it only reports the gap."""
    if action not in ACTIONS:
        raise RoleProblem('failed', 'unknown_action', 'Unknown role action: ' + str(action))
    role, project = identity(role, project)
    if _refuses_lead_agent(role, agent):
        raise RoleProblem('failed', 'lead_agent', LEAD_AGENT_REFUSAL)
    store = store or (admin.store if admin is not None else st.Store())
    records = RoleRecords(store)
    adapter = native or Native(project)
    if action == 'reconcile' and rebind:
        try:
            existing = records.get(role, project, include_unstarted=True, strict=True)
        except (OSError, ValueError, st.StoreError):
            return _result('reconcile', role, project, None, outcome='held', code='rebind_record_unavailable',
                           message='The protected role record could not be read.')
    elif card_check:
        with st.admission_lock(store):
            card_check()
            existing = records.get_locked(role, project, include_unstarted=True, strict=True)
            binding = switch_card_binding(existing, action=action)
            if (card_target is not None and binding != card_target) or (action == 'bring-back' and card_target is None):
                raise RoleProblem('held', 'card_changed', 'The approved target binding could not be verified.')
    else:
        existing = records.get(role, project, include_unstarted=True)
    place = placement(role, project)
    if action == 'status':
        pending = existing.get('pending') if existing else None
        if isinstance(pending, dict) and pending.get('first_launch') is True:
            return _result(action, role, project, existing, code='role_launch_pending', native_state='unknown')
        if settled_standing_role(existing) and existing['state'] == 'running':
            try:
                process = standing_role_process(existing)
            except RoleProblem as error:
                return _result(action, role, project, existing, outcome=error.outcome,
                               code=error.code, message=error.message)
            return _result(action, role, project, existing, code='status_ok',
                           native_state='live' if process is not None else 'absent')
        live = adapter.terminal_live(existing.get('terminal')) if existing else None
        native_state = 'live' if live else ('absent' if existing else 'unstarted')
        return _result('status', role, project, existing, code='status_ok',
                       native_state=native_state, observed_at=time.time())

    if action not in ('park', 'retire') and (problem := _director_branch_problem(role, place, existing)):
        return _result(action, role, project, existing, outcome='held', code=problem[0],
                       native_state='unstarted' if existing is None else 'unknown',
                       message=problem[1])

    pending = existing.get('pending') if existing else None
    if (action in ('reconcile', 'bring-back') and existing
            and isinstance(pending, dict) and pending.get('kind') == 'role_launch'):
        try:
            if action == 'reconcile':
                cleared = _clear_failed_start(records, adapter, existing, place, effect_check=effect_check)
                if cleared is not None:
                    return cleared
            existing, adopted = _settle_abandoned_pending(
                records, adapter, existing, place,
                effect_check=effect_check if action == 'reconcile' else (card_check or effect_check),
            )
            if adopted is not None:
                authority = effect_check if action == 'reconcile' else (card_check or effect_check)
                if authority or reassociate:
                    adopted = _reassociated(records, adapter, adopted, effect_check=authority)
                return dict(_refresh_lead_sidebar(adapter, adopted, effect_check=authority), action=action)
            pending = existing.get('pending')
        except RoleProblem as problem:
            latest = _latest_first_launch_record(records, existing)
            return _result(action, role, project, latest, outcome=problem.outcome,
                           code=problem.code, message=problem.message)
        except (OSError, ValueError, st.StoreError):
            latest = _latest_first_launch_record(records, existing)
            return _result(action, role, project, latest, outcome='held', code='rebind_record_unavailable',
                           message='The protected role binding could not be read or written.')
    if action == 'reconcile':
        if (rebind and role == 'director' and isinstance(pending, dict)
                and pending.get('kind') == 'role_launch' and pending.get('action') == 'reestablish'):
            return _reconcile_pending_director(records, adapter, existing, place, effect_check)
        if (isinstance(pending, dict) and pending.get('kind') == 'role_launch'
                and pending.get('action') in ('bring-back', 'restart') and 'run_holder' in pending):
            result = _reconcile_bring_back(records, adapter, existing, place, allow_run_use=rebind, effect_check=effect_check)
            return _refresh_lead_sidebar(adapter, result, effect_check=effect_check)
        if rebind:
            result = _reconcile_reopened(records, adapter, existing, place, effect_check=effect_check,
                                         director_relaunch=director_relaunch)
            if effect_check or reassociate:
                result = _reassociated(records, adapter, result, effect_check=effect_check)
            return _refresh_lead_sidebar(adapter, result, effect_check=effect_check)
    if isinstance(pending, dict) and (pending.get('kind') == 'role_launch' or 'run_request' in pending):
        return _result(action, role, project, existing, outcome='held', code='role_launch_pending',
                       message='The prior role attempt is pending. Inspect the recorded pane and native request.')

    if action == 'reconcile':
        if not existing:
            return _result('reconcile', role, project, None, code='no_record', native_state='unstarted')
        live = adapter.terminal_live(existing.get('terminal'))
        if live and effect_check and _missing_process(existing):
            if existing['state'] != 'running' or pending is not None:
                raise _rebind_hold('process_unverified', 'The role is not settled and running.')
            result = _reconcile_reopened(records, adapter, existing, place, effect_check=effect_check, repair_only=True)
            if not result['ok'] or 'unproved' in result:
                reason = (result.get('unproved') or result)['code']
                raise _rebind_hold('process_unverified', f'The live provider process could not be proved ({reason}).')
            if role == 'lead':
                result.setdefault('warnings', []).append(
                    f'The Orca parent of lead {project} was not checked during process repair. Run reconcile again.')
            return result
        matched = False

        def compare(row):
            nonlocal matched
            if row == existing:
                matched = True
                if not live:
                    row.update(state='parked', pending=None)

        updated = records.change(role, project, compare)
        if not matched:
            return _result(action, role, project, updated, outcome='held', code='role_record_changed')
        if live:
            return _refresh_lead_sidebar(adapter, _result(
                'reconcile', role, project, updated, code='reconciled_live', native_state='live'), pane=live)
        return _result('reconcile', role, project, updated, code='reconciled_exited', native_state='absent')

    if action == 'retire':
        return _retire_role(records, adapter, role, project, existing)

    if action == 'park':
        if not existing:
            return _result(action, role, project, None, code='already_parked', native_state='absent')
        state, shown = _retire_terminal_state(adapter, existing)
        current = records.get(role, project, include_unstarted=True)
        if current != existing:
            return _result(action, role, project, current, outcome='held', code='role_record_changed')
        op_proof, closed_reason = (_operator_closed_check(existing, shown)
                                   if state == 'unknown' and existing.get('terminal') else (None, None))
        if op_proof is not None:
            state = 'exited'
        if state == 'unknown' and existing.get('terminal'):
            return _result(action, role, project, existing, outcome='held', code='terminal_state_unknown',
                           message=closed_reason or 'Orca could not verify the recorded role terminal for close.')
        closed = _local_role_call(adapter, 'terminal', 'close', '--terminal', existing['terminal'], write=True) if state == 'live' else None
        proof = op_proof or _role_exit_proof(existing, shown, closed)
        if state == 'live' and proof is None:
            refused = closed.get('ok') is False and closed.get('code') in (
                'terminal_stop_live', 'terminal_tab_pinned', 'invalid_argument',
            )
            return _result(action, role, project, existing, outcome='held' if refused else 'unknown',
                           code='terminal_still_live' if refused else 'terminal_close_unverified',
                           message='Orca did not confirm that the role terminal stopped.')
        prior = runtime_binding(existing)
        matched = False

        def _mark(row):
            nonlocal matched
            if row != existing:
                return
            matched = True
            row['state'] = 'parked'
            row['pending'] = None
            if proof is not None:
                row['exit_proof'] = proof
            if prior.get('terminal') and prior.get('incarnation'):
                hist = row.setdefault('runtime_history', [])
                hist.append({'prior': prior, 'kind': action, 'observed_at': time.time()})
                del hist[:-16]

        updated = records.change(role, project, _mark)
        if not matched:
            return _result(action, role, project, updated, outcome='held', code='role_record_changed')
        _sidebar_best_effort(adapter, updated, status='todo', comment='parked')
        return _result(action, role, project, updated, code='parked', native_state='absent')

    # start / resume / reestablish / switch / bring-back
    route = _route_from_options(role, project=project, agent=agent, model=model, effort=effort, existing=existing)
    if pending or (existing and existing.get('retire_close')):
        return _result(action, role, project, existing, outcome='held', code='role_operation_pending',
                       message='The prior role operation still needs readback.')
    if action in ('resume', 'bring-back') and settled_standing_role(existing) and (
            action == 'bring-back' or existing['boot_id'] == st.boot_id()):
        try:
            process = standing_role_process(existing)
        except RoleProblem as error:
            return _result(action, role, project, existing, outcome=error.outcome, code=error.code, message=error.message)
        if process is not None:
            if route != existing['effective_route']:
                return _result(action, role, project, existing, outcome='held', code='route_change_requires_exit',
                               message='Exit the running provider normally before selecting a different route.')
            restored = _reconcile_fenced_role(records, adapter, existing, effect_check=card_check or effect_check,
                                              observed=process)
            if restored['code'] == 'reconciled_live' and not restored['warnings']:
                live = _native_field(_local_role_call(adapter, 'terminal', 'show', '--terminal', existing['terminal']),
                                     'terminal')
                if _exact_role_pane(live, restored['record']):
                    _present_live_role(writes_checked(adapter, card_check or effect_check), restored['record'], live, route)
            return dict(restored, action=action,
                        code='already_running' if restored['code'] == 'reconciled_live' else restored['code'])
    outgoing_shell = None
    if action in ('start', 'resume', 'bring-back') and existing and existing.get('state') == 'running':
        from om_admin_fam_pod import _reply_runtime

        reply = _local_role_call(adapter, 'terminal', 'show', '--terminal', existing['terminal']) if existing.get('terminal') else {}
        live = _native_field(reply, 'terminal')
        exact_connected = (_reply_runtime(reply) == existing.get('orca_runtime')
                           and _exact_role_pane(live, existing) and live.get('connected') is True)
        already_live = False
        if exact_connected and action == 'start' and admitted_route(existing) == route:
            already_live = True
        elif exact_connected and action in ('resume', 'bring-back'):
            try:
                pane_state, pane_proc = _inspect_live_role_pane(adapter, existing['orca_runtime'], live, existing, route)
            except RoleProblem as problem:
                return _result(action, role, project, existing, outcome=problem.outcome,
                               code=problem.code, message=problem.message)
            if pane_state == 'live_provider':
                already_live = True
            elif pane_state == 'shell_only':
                outgoing_shell = pane_proc
        if already_live:
            _present_live_role(writes_checked(adapter, card_check or effect_check), existing, live, route)
            return _result(action, role, project, existing, code='already_running', native_state='live')
    cross_runtime_bring_back = None
    parked_lead_resume_missing = False
    launch_action = action
    listed_tab = False
    vanished_running = False
    vanished_proved = False
    allow_forward_generation = False
    same_boot = bool(existing and existing.get('boot_id') == st.boot_id())
    cross_boot = bool(existing and not same_boot
                      and UUID_RE.fullmatch(str(existing.get('boot_id')))
                      and UUID_RE.fullmatch(str(st.boot_id())))
    parked_lead_resume = bool(action == 'resume' and role == 'lead' and existing and existing['state'] == 'parked')
    if (action in ('resume', 'bring-back') and existing and outgoing_shell is None
            and existing['state'] in ('running', 'parked', 'retired')
            and (same_boot or (cross_boot and (
                (action == 'bring-back' and card_check is None and existing['state'] in ('running', 'parked', 'retired'))
                or parked_lead_resume)))
            and existing.get('host') == 'local'
            and (existing.get('worktree'), existing.get('branch')) == (place['worktree'], place['branch'])
            and (existing.get('requested_route') == existing.get('effective_route') == route or parked_lead_resume)
            and HANDLE.fullmatch(str(existing.get('terminal'))) and RUN.fullmatch(str(existing.get('run')))
            and SESSION.fullmatch(str(existing.get('provider_session')))):
        try:
            from om_admin_fam_pod import _reply_runtime

            before_rows = None
            before_rt = None
            if parked_lead_resume:
                before_rows, before_rt = _rebind_inventory(adapter)
            reply = _local_role_call(adapter, 'orchestration', 'run-show', '--id', existing['run'])
            runtime = _reply_runtime(reply)
            missing_run = (reply.get('ok') is False and reply.get('outage') is not True
                           and reply.get('code') == 'run_not_found')
            if parked_lead_resume and missing_run:
                if '_meta' in reply and runtime != before_rt:
                    raise RoleProblem('held', 'rebind_runtime_changed' if runtime else 'run_runtime_unverified',
                                      'The Orca runtime changed between reads; send the same request again.')
                try:
                    after_rows, after_rt = _rebind_inventory(adapter, before_rt)
                except RoleProblem as problem:
                    if problem.code == 'rebind_runtime_changed':
                        raise RoleProblem('held', 'rebind_runtime_changed',
                                          'The Orca runtime changed between reads; send the same request again.') from None
                    raise
                if any(existing['terminal'] in inv
                       or any(row['worktreePath'] == existing['worktree'] for row in inv.values())
                       for inv in (before_rows, after_rows)):
                    raise RoleProblem('held', 'role_pane_conflict',
                                      'A live or unproved pane occupies the role or its previous handle.')
                parked_lead_resume_missing = True
                launch_action = 'reestablish'
                cross_runtime_bring_back = after_rt
                runtime = None
            else:
                if parked_lead_resume:
                    if runtime and runtime != before_rt:
                        raise RoleProblem('held', 'rebind_runtime_changed',
                                          'The Orca runtime changed between reads; send the same request again.')
                    if not runtime:
                        raise RoleProblem('held', 'run_runtime_unverified',
                                          'Orca did not prove the retained Run runtime.')
                _diagnose_parked_lead_run(adapter, existing, project, action, reply, runtime, require_inventory=True)
            if action == 'bring-back' and not runtime:
                raise RoleProblem('held', 'run_runtime_unverified', 'Orca did not prove the retained Run runtime.')
            if runtime and runtime != existing.get('orca_runtime'):
                rows, _ = _rebind_inventory(adapter, runtime)
                # Across boots (or a route change), resume can diagnose a parked lead but cannot adopt a tab.
                diagnose_only = action == 'resume' and (cross_boot or existing.get('effective_route') != route)
                if existing['terminal'] in rows:
                    if diagnose_only:
                        raise _rebind_hold('old_pane_unverified', 'The previous handle is still listed. Inspect the tab in Orca.')
                    pane = rows[existing['terminal']]
                    if (same_boot and existing['state'] == 'running' and existing.get('pending') is None
                            and pane.get('connected') is True and pane.get('orphaned') is False
                            and pane.get('executionHostId') == 'local'
                            and pane.get('incarnationId') == existing.get('incarnation')
                            and pane.get('worktreePath') == place['worktree']):
                        adopted = _reconcile_reopened(records, adapter, existing, place, effect_check=card_check,
                                                     expected_runtime=runtime)
                        return dict(_refresh_lead_sidebar(adapter, adopted), action=action)
                    raise _rebind_hold('old_pane_unverified', 'The recorded handle is still listed after the runtime changed.')
                panes, tabs = _role_tabs(adapter, runtime, place['worktree'])
                if diagnose_only and (panes or tabs):
                    raise _rebind_hold('ambiguous', 'The lead workspace still has a tab. Inspect the tab in Orca.')
                if any(pane['connected'] for pane in panes):
                    adopted = _reconcile_reopened(records, adapter, existing, place, effect_check=card_check,
                                                 expected_runtime=runtime)
                    return dict(_refresh_lead_sidebar(adapter, adopted), action=action)
                if panes or tabs:
                    raise _rebind_hold('ambiguous', 'An unproved restored tab remains in the reserved role workspace.')
                if action == 'bring-back':
                    shown = _local_role_call(adapter, 'terminal', 'show', '--terminal', existing['terminal'])
                    if (shown.get('ok') is not False or shown.get('outage') is not False
                            or shown.get('code') != 'terminal_handle_stale' or _reply_runtime(shown) != runtime):
                        raise _rebind_hold('old_pane_unverified', 'Orca did not prove the previous role handle stale.')
                    if same_boot and not _prove_session_absent(existing):
                        raise _rebind_hold('process_unverified',
                                           'The previous standing-role session or handle is not positively absent.')
                    if existing['state'] == 'running':
                        vanished_running = True
                    vanished_proved = True
                    allow_forward_generation = True
                    cross_runtime_bring_back = runtime
                else:
                    _diagnose_parked_lead_run(adapter, existing, project, action, reply, runtime,
                                              require_inventory=False, check_live=True)
                    raise _rebind_hold('operator_recovery_required', 'No restored role tab was found. Starting a replacement '
                                       'across Orca runtimes requires explicit operator recovery of the retained Run.')
            elif (runtime and runtime == existing.get('orca_runtime')
                    and action == 'bring-back' and same_boot
                    and (existing['state'] == 'running'
                         or (card_check is None and existing['state'] in ('parked', 'retired')))):
                rows, _ = _rebind_inventory(adapter, runtime)
                listed_tab = existing['terminal'] in rows
                if not listed_tab:
                    panes, tabs = _role_tabs(adapter, runtime, place['worktree'])
                    if any(pane['connected'] for pane in panes):
                        raise RoleProblem('held', 'role_pane_conflict',
                                          'A live pane occupies the reserved role worktree.')
                    if panes or tabs:
                        raise _rebind_hold('ambiguous',
                                           'An unproved tab remains in the reserved role workspace.')
                    shown = _local_role_call(adapter, 'terminal', 'show', '--terminal', existing['terminal'])
                    # As for switch, Orca can report the program's exit without an operator close.
                    pane = _native_field(shown, 'terminal')
                    if not (_saved_role_exit(existing)
                            or (_reply_runtime(shown) == runtime and _exact_role_exit(pane, existing))):
                        closed_reason = tab_closed_reason(
                            shown, runtime, existing['terminal'], incarnation=existing.get('incarnation'),
                            pane_key=existing.get('pane_key'), session=existing.get('provider_session'),
                            worktree=existing.get('worktree'),
                        )
                        if closed_reason is not None:
                            message = (closed_reason if _reply_runtime(shown) == runtime
                                       and _is_operator_close_pane(pane, existing['terminal'])
                                       else 'Orca did not prove the previous role handle absent.')
                            raise _rebind_hold('old_pane_unverified', message)
                    if not _prove_session_absent(existing):
                        raise _rebind_hold('process_unverified',
                                           'The previous standing-role session or handle is not positively absent.')
                    if existing['state'] == 'running':
                        vanished_running = True
                    vanished_proved = True
                    allow_forward_generation = True
        except RoleProblem as problem:
            return _result(action, role, project, existing, outcome=problem.outcome,
                           code=problem.code, message=problem.message)
    fresh_session = False
    outgoing_provider = None
    if action == 'restart':
        if any(value is not None for value in (agent, model, effort, handoff)):
            return _result(action, role, project, existing, outcome='failed', code='route_override_refused',
                           message='Restart keeps the exact same model, effort and settings; use switch for route changes.')
        if (not settled_standing_role(existing) or existing.get('state') != 'running'
                or existing.get('boot_id') != st.boot_id()
                or existing.get('requested_route') != existing.get('effective_route')
                or existing.get('effective_route') != route):
            return _result(action, role, project, existing, outcome='held', code='restart_seat_unverified',
                           message='Restart requires a live, settled running seat on the current boot with unchanged route.')
        try:
            retained_session = _bring_back_session(existing, place, route, allow_running_shell=True)
            restart_runtime = existing.get('orca_runtime')
            if not isinstance(restart_runtime, str) or not c.ORCA_RUNTIME_ID.fullmatch(restart_runtime):
                raise RoleProblem('held', 'run_runtime_unverified', 'The retained role lacks a proved Orca runtime.')
            outgoing_provider = _verify_idle_seat_for_restart(adapter, restart_runtime, existing, route)
        except RoleProblem as problem:
            return _result(action, role, project, existing, outcome=problem.outcome,
                           code=problem.code, message=problem.message)
    elif card_check and action == 'bring-back':
        try:
            retained_session = _bring_back_session(
                existing, place, route,
                allow_running_shell=outgoing_shell is not None or vanished_running or listed_tab,
            )
        except RoleProblem as problem:
            return _result(action, role, project, existing, outcome=problem.outcome,
                           code=problem.code, message=problem.message)
    else:
        retained_session = None
        if vanished_running and action == 'bring-back':
            session = existing.get('provider_session')
            if not (isinstance(session, str) and SESSION.fullmatch(session)
                    and route['agent'] in ('claude', 'codex')
                    and _retained_session_file(session, place, route)):
                fresh_session = True
    first = existing is None or (existing.get('state') in ('unstarted', 'reserved', 'parked', 'retired')
                                 and existing.get('run') is None and existing.get('terminal') is None)
    if (first or action == 'start') and not _role_folder_exists(place):
        # A start without its folder got no usable reply from Orca and stayed pending.
        folder = pathlib.Path(place['worktree']).name
        return _result(action, role, project, existing, outcome='held', code='role_worktree_missing',
                       native_state='unstarted' if existing is None else 'unknown',
                       message=f"The folder {place['worktree']} does not exist. Nothing was started. Create it, then start "
                               f"again: omctl tasks add {place['project']} {folder} origin/main "
                               f"--branch {place['branch']} apply")
    if first and not card_check:
        draft, words = _role_launch_spec(action, role, existing, place, route)
        saved = _launch_first_role(role, project, records, adapter, draft, words, existing=existing, action=action)
    else:
        try:
            if first:
                draft, words = _role_launch_spec(action, role, existing, place, route)
                attempt = _RoleLaunch(records, role, project, existing, card_check)
                saved = _launch_first_card_role(attempt, adapter, draft, words)
            else:
                saved = _launch_role(launch_action, role, project, records, adapter, existing, place, route,
                                     card_check=card_check, retained_session=retained_session,
                                     outgoing_shell=outgoing_shell, outgoing_provider=outgoing_provider,
                                     cross_runtime=cross_runtime_bring_back,
                                     effect_check=effect_check, vanished_running=vanished_running, vanished_proved=vanished_proved,
                                     fresh_session=fresh_session, listed_tab=listed_tab,
                                     allow_forward_generation=allow_forward_generation, operation_id=operation_id,
                                     parked_lead_resume_missing=parked_lead_resume_missing)
        except RoleProblem as problem:
            latest = None
            with contextlib.suppress(OSError, ValueError, st.StoreError):
                latest = records.get(role, project, include_unstarted=True)
            return _result(action, role, project, latest, outcome=problem.outcome, code=problem.code,
                           message=problem.message)
    presented = writes_checked(adapter, card_check or effect_check)
    _sidebar_best_effort(presented, saved, status='in-progress')
    _lead_parent_best_effort(presented, saved)
    if action == 'restart':
        result_message = (
            'Restarted with the same settings and conversation. '
            'Session-only wakes cannot be read from outside and are not preserved across a restart.'
        )
    elif parked_lead_resume and not first:
        result_message = (
            'Started fresh: the old work list was gone, so the old conversation does not continue.'
            if parked_lead_resume_missing
            else 'Continued the old conversation.'
        )
    else:
        result_message = None
    return _result(action, role, project, saved, code='started', native_state='live', effective_route=route,
                   **({'message': result_message} if result_message else {}))


def _present_live_role(adapter, record, pane, route):
    title = pane.get('title')
    title = title.strip() if isinstance(title, str) else ''
    show_title = not title or (title != launch_title(record) and
                               _is_legacy_role_title(record['role'], title, route, project=record.get('project')))
    _sidebar_best_effort(adapter, record if show_title else dict(record, terminal=None), status='in-progress')
    _lead_parent_best_effort(adapter, record)


def _refresh_lead_sidebar(adapter, result, *, pane=None, effect_check=None):
    """Retry placement and normalize legacy naming after a verified recovery. Each write asks `effect_check` again."""
    row = result.get('record')
    if not result.get('ok') or result.get('native_state') != 'live' or not row or row.get('role') != 'lead':
        return result
    adapter = writes_checked(adapter, effect_check)
    parent_warnings = []
    parent = _lead_parent_best_effort(adapter, row, allow_director_move=True, warnings=parent_warnings)
    if parent == 'set':
        info = resolve_lead_parent(row.get('project'))
        result['sidebar_parent'] = ('set to ★ Director' if info['scope'] == 'global'
                                    else f"set to {row.get('project')} Director")
    if parent_warnings:
        result['warnings'] = list(result.get('warnings') or ()) + parent_warnings
    if pane is None:
        try:
            pane = adapter.terminal_live(row.get('terminal'))
        except Exception:
            pane = None
    title = pane.get('title') if _exact_role_pane(pane, row) else None
    rename = isinstance(title, str) and _is_legacy_role_title('lead', title, admitted_route(row),
                                                              project=row['project'])
    _sidebar_best_effort(adapter, row if rename else dict(row, terminal=None), name_only=True)
    return result


def _dev_lead_place(trees):
    """(worktree id, place) of the os lead under ★ Director: the place that makes it first, None when it is
    first already. None as a whole when Orca's list does not prove it. Orca sorts by manualOrder, else sortOrder."""
    def exact(role, *project):
        rows = [row for row in trees if row['path'] == placement(role, *project)['worktree']
                and row['host_id'] == 'local' and row['is_main'] is False and not row['is_archived']]
        return rows[0] if len(rows) == 1 else None

    def place(row):
        value = row['raw'].get('manualOrder')
        return row['raw'].get('sortOrder') if value is None else value

    director, lead = exact('director'), exact('lead', 'os')
    if director is None or lead is None or lead['parent_worktree_id'] != director['id']:
        return None
    others = [place(row) for row in trees if row['parent_worktree_id'] == director['id'] and not row['is_archived']
              and row is not lead]
    if any(type(value) not in (int, float) or not math.isfinite(value) for value in (place(lead), *others)):
        return None
    return lead['id'], None if all(place(lead) > other for other in others) else math.floor(max(others)) + 1


def _keep_dev_lead_first(store, adapter, trees, runtime):
    """j3w1: the os lead is always first under the Director (#1353). Only its own place is ever written.
    Returns the line to say; what Orca refuses is said once for each answer and Orca version."""
    import om_monitor
    from om_admin_fam_pod import worktree_inventory_snapshot

    found = _dev_lead_place(trees)
    if found is None or found[1] is None:
        return None
    code = adapter.set_dev_lead_place(runtime, *found)
    if code is None:
        after, _, _ = worktree_inventory_snapshot(adapter)
        code = None if after is not None and _dev_lead_place(after) == (found[0], None) else 'not_first'
    try:
        version = (c.ORCA_ROOT / 'VERSION').read_text().strip()
    except OSError:
        version = 'unknown'
    mark = code and f'lead-place:{version}:{code}'

    def said(watch):
        before = [key for key in watch['seen'] if key.startswith('lead-place:')]
        for key in before:
            del watch['seen'][key]
        if mark:
            watch['seen'][mark] = time.time()
        return mark in before

    known = om_monitor.watch_change(store, said)
    if code is None:
        return 'os lead set first under ★ Director.'
    return None if known else f'os lead could not be set first under ★ Director ({code}).'


def repair_missing_sidebar_parents(store, *, native=None):
    """Retry missing parent links using reserved leads and exact start-ready task receipts."""
    from om_admin_fam_pod import worktree_inventory_snapshot
    from om_start_ready import StartReadyEnv, StartReadyRefused, _read_state_records_readonly

    leads = {row['project']: row for row in RoleRecords(store).inspect_rows()['rows'] if row['role'] == 'lead'}
    if not leads:
        return []
    trees, runtime, _ = worktree_inventory_snapshot(native or Native())
    if trees is None:
        return []
    missing = {row['path']: row for row in trees if row['host_id'] == 'local' and row['is_main'] is False
               and not row['is_archived'] and row['parent_worktree_id'] is None and isinstance(row['path'], str)}
    repaired = []
    for repo, lead in leads.items():
        adapter = native or Native(repo)
        if lead['worktree'] in missing and _lead_parent_best_effort(adapter, lead, trees=trees) == 'set':
            info = resolve_lead_parent(repo, trees=trees)
            target_label = '★ Director' if info['scope'] == 'global' else f'{repo} Director'
            repaired.append(f'{repo} lead parent set to {target_label}.')
        # Start-ready is a writer that always asks for the default parent. A receipt
        # for its exact live terminal distinguishes this path from a lead override.
        if repo != 'os' or not any(
                pathlib.Path(path).parent == pathlib.Path(lead['worktree']).parent
                and pathlib.Path(path).name.startswith('issue-') for path in missing):
            continue
        try:
            receipts = _read_state_records_readonly(StartReadyEnv())
        except StartReadyRefused:
            continue
        for receipt in receipts:
            path = receipt['worktree']
            child = missing.get(path)
            if (receipt['state'] != 'launched' or child is None or
                    pathlib.Path(path) != pathlib.Path(lead['worktree']).with_name(f"issue-{receipt['issue']}")):
                continue
            handle, incarnation = receipt.get('terminal_handle'), receipt.get('incarnation_id')
            if not HANDLE.fullmatch(str(handle)) or not isinstance(incarnation, str) or not incarnation:
                continue
            try:
                pane = adapter.terminal_live(handle)
                if (not _exact_role_pane(pane, {'terminal': handle, 'incarnation': incarnation, 'worktree': path})
                        or pane.get('worktreeId') != child['id'] or pane.get('orphaned') is not False):
                    continue
                if adapter.apply_missing_parent(path, lead['worktree'], child_id=child['id'],
                                                child_instance=child['instance_id']) == 'set':
                    from om_admin_fam_pod import clean

                    name = clean(child['raw'].get('displayName'), 120) or pathlib.Path(path).name
                    repaired.append(f'{name} parent set to {repo} lead.')
            except (OSError, ValueError, subprocess.TimeoutExpired):
                continue
    placed = _keep_dev_lead_first(store, native or Native(), trees, runtime) if 'os' in leads else None
    return repaired + ([placed] if placed else [])


def _change_first_launch(records, expected, update, *, effect_check=None):
    """Settle only the same protected launch, allowing independent record updates."""
    def compare(row):
        from om_admin import Refusal

        if (row.get('pending') != expected['pending'] or proof_binding(row) != proof_binding(expected)
                or any(row.get(key) != expected.get(key) for key in ('state', 'retire_close', 'session_conflict'))):
            raise RoleProblem('unknown', 'role_record_changed', 'The protected first launch changed after dispatch.')
        if effect_check:
            try:
                effect_check()
            except Refusal as error:
                raise RoleProblem('held', error.code, str(error)) from None
        update(row)

    return records.change(expected['role'], expected['project'], compare)


def _latest_first_launch_record(records, record):
    pending = record.get('pending') if record else None
    if isinstance(pending, dict) and pending.get('first_launch') is True:
        with contextlib.suppress(OSError, ValueError, st.StoreError):
            return records.get(record['role'], record['project'], include_unstarted=True, strict=True) or record
    return record


def _first_launch_pane(adapter, binding, *, expected_pty=None):
    result, _ = _rebind_read(adapter, 'terminal', 'show', '--terminal', binding['terminal'],
                             runtime=binding['orca_runtime'])
    pane = result.get('terminal')
    if (not _exact_role_pane(pane, binding) or pane.get('connected') is not True
            or pane.get('orphaned') is not False or (expected_pty is not None and pane.get('ptyId') != expected_pty)):
        raise _rebind_hold('pane_unverified', 'Orca did not prove the exact first-launch pane.')
    return pane


def _first_launch_receipt(runtime, binding, run):
    run_id = run.get('id') if isinstance(run, dict) else None
    holder = _role_run_binding(run, run_id) if isinstance(run_id, str) and RUN.fullmatch(run_id) else None
    if holder is None or holder[0] != binding['terminal'] or holder[1] < 1:
        raise _rebind_hold('run_binding_unverified', 'Orca did not prove the first-launch Run holder and generation.')
    return {'id': run_id, 'generation': holder[1], 'runtime': runtime, 'terminal': holder[0]}


def _confirm_first_launch(adapter, binding, receipt, *, expected_pty=None):
    def pane_identity(pane):
        tab, leaf = pane.get('tabId'), pane.get('leafId')
        key = tab + ':' + leaf if isinstance(tab, str) and tab and isinstance(leaf, str) and leaf else None
        explicit = pane.get('paneKey')
        if explicit is not None:
            if (not isinstance(explicit, str) or len(explicit) > 200 or explicit.count(':') != 1
                    or not all(explicit.split(':')) or any(char.isspace() for char in explicit)):
                raise _rebind_hold('pane_unverified', 'Orca returned an invalid first-launch pane key.')
            if key and explicit != key:
                raise _rebind_hold('pane_unverified', 'Orca returned conflicting first-launch pane keys.')
        return key or explicit, pane.get('ptyId')

    identity = pane_identity(_first_launch_pane(adapter, binding, expected_pty=expected_pty))
    _confirm_role_run(adapter, binding['orca_runtime'], receipt['id'],
                      (receipt['terminal'], receipt['generation']), pane_key=identity[0])
    if pane_identity(_first_launch_pane(adapter, binding, expected_pty=expected_pty)) != identity:
        raise _rebind_hold('pane_unverified', 'The first-launch pane changed during Run readback.')


def _publish_first_launch(records, expected, draft, receipt, *, effect_check=None):
    def publish(row):
        row.update({**draft, 'run': receipt['id'], 'run_generation': receipt['generation']})
        row.pop('lead_mail_hook_missing', None)

    return _change_first_launch(records, expected, publish, effect_check=effect_check)


def _resolve_first_launch_request(records, adapter, record, live_runtime, *, effect_check):
    from om_admin_fam_pod import _reply_runtime

    pending = record['pending']
    request, pane = pending.get('run_request'), pending.get('pane')
    if (pending.get('run_receipt') is not None or not UUID_RE.fullmatch(str(request))
            or not isinstance(pane, dict) or not HANDLE.fullmatch(str(pane.get('terminal')))):
        return record
    shown, _ = _rebind_read(adapter, 'orchestration', 'request-show', '--request', request, runtime=live_runtime)
    if (shown.get('requestId'), shown.get('method'), shown.get('state')) != (
            request, 'orchestration.runCreate', 'completed'):
        return record
    # A completed request can be replayed without a fresh Run create. Keep its original target and arguments.
    role, project = record['role'], record['project']
    reply = _local_role_call(adapter, 'orchestration', 'run-create', '--from', pane['terminal'], '--objective',
                             label(role, project), '--retry-request', request, write=True,
                             guard=_RoleLaunch(records, role, project, record, effect_check).guard)
    if _reply_runtime(reply) != live_runtime:
        return record
    if _first_launch_refused(reply):
        return _change_first_launch(records, record, lambda row: row['pending'].update(run_refused=True),
                                    effect_check=effect_check)
    if not _extract_run_id(reply):
        return record
    receipt = _first_launch_receipt(pane['orca_runtime'], pane, _native_field(reply, 'run'))
    return _change_first_launch(records, record, lambda row: row['pending'].update(run_receipt=receipt),
                                effect_check=effect_check)


def _first_launch_run_ended(adapter, receipt, runtime):
    from om_admin_fam_pod import _reply_runtime

    run_id = receipt.get('id')
    if not RUN.fullmatch(str(run_id)):
        return False
    reply = _local_role_call(adapter, 'orchestration', 'run-show', '--id', run_id)
    if _reply_runtime(reply) != runtime:
        return False
    if reply.get('ok') is False and reply.get('outage') is False and reply.get('code') == 'run_not_found':
        return True
    run = _native_field(reply, 'run')
    return (isinstance(run, dict) and run.get('id') == run_id
            and (any(str(run.get(key)).lower() in _ENDED_RUN_STATES for key in ('state', 'status'))
                 or any(isinstance(run.get(key), str) and run[key].strip() for key in _ENDED_RUN_STAMPS)))


def _recover_first_launch(records, adapter, record, place, rows, runtime, *, effect_check, proc):
    pending = record['pending']
    pane = pending.get('pane')
    route = _route(pending.get('route'))
    session, nonce = pending.get('provider_session'), pending.get('attempt')
    if (pending.get('run_dispatched') is not True or pending.get('run_refused') is True
            or not isinstance(pane, dict) or pane.get('worktree') != place['worktree']
            or pane.get('orca_runtime') != pending.get('runtime') or route is None
            or not SESSION.fullmatch(str(session)) or not NONCE_RE.fullmatch(str(nonce))
            or not HANDLE.fullmatch(str(pane.get('terminal')))):
        return None
    saved_receipt = pending['run_receipt']
    same_runtime = runtime == pane['orca_runtime']
    if not any(p['worktreePath'] == place['worktree'] and p['connected'] for p in rows.values()):
        return None
    draft = _role_launch_record(pending['action'], record, place, route, session, nonce)
    draft.update(terminal=pane['terminal'], incarnation=pane.get('incarnation'), orca_runtime=pane['orca_runtime'],
                 session_reuse=pending['session_reuse'])
    if not same_runtime:
        replacement = _rebind_pane(rows, draft)
        draft.update(terminal=replacement['handle'], incarnation=replacement['incarnationId'], orca_runtime=runtime)
    selected_pane = _first_launch_pane(adapter, draft)
    current, _ = _rebind_read(adapter, 'orchestration', 'run-current', '--from', draft['terminal'], runtime=runtime)
    if current.get('run') is None:
        return None
    receipt = _first_launch_receipt(runtime, draft, current['run'])
    if (receipt['id'] != saved_receipt.get('id') or type(saved_receipt.get('generation')) is not int
            or (receipt != saved_receipt if same_runtime else receipt['generation'] < saved_receipt['generation'])):
        raise _rebind_hold('run_binding_unverified', 'The observed Run differs from the saved first-launch receipt.')
    draft.update(run=receipt['id'], run_generation=receipt['generation'])
    observed = _reconcile_process_observation(draft, proc=proc)
    if observed is None:
        return None
    inherited = observed.get('handle')
    old_pty = pane.get('pty_id')
    reattached = (not same_runtime and inherited == pane['terminal'] and isinstance(old_pty, str) and old_pty
                  and selected_pane.get('ptyId') == old_pty)
    if inherited != draft['terminal'] and not reattached:
        raise _rebind_hold('process_unverified', 'The standing provider does not prove the selected first-launch pane.')
    draft['provider_process'] = observed['process']
    _confirm_first_launch(adapter, draft, receipt, expected_pty=old_pty if reattached else None)
    saved = _publish_first_launch(records, record, draft, receipt, effect_check=effect_check)
    return _result('reconcile', record['role'], record['project'], saved,
                   code='first_launch_recovered', native_state='live')


def _first_launch_refused(reply):
    return (isinstance(reply, dict) and reply.get('ok') is False and reply.get('outage') is False
            and reply.get('code') == 'invalid_argument')


def _first_launch_attempt(adapter, action, draft):
    """What a first start saves before it asks for its tab. Reconcile settles the attempt from these fields alone."""
    _, dispatch_runtime = _rebind_inventory(adapter)
    return {'kind': 'role_launch', 'action': action, 'first_launch': True, 'attempt': draft['status_nonce'],
            'route': draft['effective_route'], 'boot_id': draft['boot_id'], 'provider_session': draft['provider_session'],
            'session_reuse': draft['session_reuse'], 'dispatch_runtime': dispatch_runtime}


def _launch_first_role(role, project, records, adapter, draft, words, *, existing, action):
    from om_admin_fam_pod import _reply_runtime

    attempt = _RoleLaunch(records, role, project, existing)
    pending = _first_launch_attempt(adapter, action, draft)
    with attempt.guard():
        attempt.change(lambda row: row.update(pending=pending), locked=True,
                       create=dict(placement(role, project), state='unstarted') if existing is None else None)

    def unknown(code, message):
        record = attempt.saved
        with contextlib.suppress(OSError, ValueError, st.StoreError):
            record = records.get(role, project, include_unstarted=True, strict=True) or record
        return RoleProblem('unknown', code, message, record=record)

    def remember(**fields):
        attempt.saved = _change_first_launch(records, attempt.saved, lambda row: row['pending'].update(fields))

    def clear():
        attempt.saved = _change_first_launch(records, attempt.saved, lambda row: row.update(pending=None))

    def close_if_unbound():
        with contextlib.suppress(RoleProblem, OSError, ValueError, st.StoreError, subprocess.TimeoutExpired):
            # A concurrent reconcile may already have published this pane and Run.
            with attempt.guard():
                _first_launch_pane(adapter, draft, expected_pty=pane.get('pty_id'))
                active, _ = _rebind_read(adapter, 'orchestration', 'run-current', '--from', draft['terminal'],
                                         runtime=draft['orca_runtime'])
                if 'run' not in active or active['run'] is not None:
                    return False
                _first_launch_pane(adapter, draft, expected_pty=pane.get('pty_id'))
                closed = adapter.orca('terminal', 'close', '--terminal', draft['terminal'], write=True)
                if (_reply_runtime(closed) == draft['orca_runtime']
                        and _positive_role_close(closed, draft['terminal'])):
                    attempt.change(lambda row: row.update(pending=None), locked=True)
                    return True
        return False

    try:
        created = _role_dispatch(adapter.orca, words, draft, write=True)
    except (OSError, ValueError, st.StoreError, subprocess.TimeoutExpired):
        created = {}
    runtime = _reply_runtime(created)
    if _first_launch_refused(created):
        clear()
        raise RoleProblem('failed', 'launch_failed', 'Orca refused to create the first role terminal.')
    term = _native_field(created, 'terminal') if isinstance(created, dict) else None
    handle = term.get('handle') if isinstance(term, dict) else None
    if not runtime or not isinstance(handle, str) or not HANDLE.fullmatch(handle):
        with contextlib.suppress(RoleProblem, OSError, ValueError, st.StoreError):
            if runtime is None:
                _, runtime = _rebind_inventory(adapter)
            remember(runtime=runtime)
        raise unknown('role_create_unverified', 'Orca did not confirm terminal creation. Inspect the pending launch.')
    draft.update(terminal=handle, incarnation=term.get('incarnationId'), orca_runtime=runtime)
    pane = {key: draft[key] for key in ('terminal', 'incarnation', 'orca_runtime', 'worktree')}
    if isinstance(term.get('ptyId'), str) and term['ptyId']:
        pane['pty_id'] = term['ptyId']
    try:
        attempt.remember_effect(runtime=runtime, pane=pane)
    except RoleProblem as error:
        # The existing writer records a receipt for the same attempt even if another record update wins.
        current = records.get(role, project, include_unstarted=True, strict=True) or {}
        evidence = current.get('pending') or {}
        if (proof_binding(current) == proof_binding(attempt.saved) and evidence.get('pane') == pane
                and all(evidence.get(key) == value for key, value in pending.items())):
            attempt.saved = current
            close_if_unbound()
        raise unknown(error.code, error.message) from None
    except (OSError, ValueError, st.StoreError):
        raise unknown('role_effect_unavailable', 'The first-launch pane receipt could not be saved.') from None

    try:
        _first_launch_pane(adapter, draft, expected_pty=pane.get('pty_id'))
        active, _ = _rebind_read(adapter, 'orchestration', 'run-current', '--from', handle, runtime=runtime)
        if 'run' not in active or active['run'] is not None:
            raise _rebind_hold('run_conflict', 'Orca did not prove that the first-launch pane has no Run.')
        remember(run_dispatched=True)
        try:
            _first_launch_pane(adapter, draft, expected_pty=pane.get('pty_id'))
        except RoleProblem:
            remember(run_dispatched=False)
            raise
        created_run = adapter.orca('orchestration', 'run-create', '--from', handle, '--objective',
                                   label(role, project), write=True)
        if _first_launch_refused(created_run) and _reply_runtime(created_run) in (None, runtime):
            remember(run_refused=True)
            if close_if_unbound():
                raise RoleProblem('failed', 'run_bind_failed', 'Orca did not bind a Run for the role terminal.')
            raise unknown('run_bind_failed', 'Orca did not bind a Run. Reconcile the pending terminal close.')
        request = created_run.get('run_request') if isinstance(created_run, dict) else None
        if isinstance(request, str) and UUID_RE.fullmatch(request):
            remember(run_request=request)
        if _reply_runtime(created_run) != runtime or not _extract_run_id(created_run):
            raise unknown('run_bind_failed', 'Orca did not confirm binding a Run. Reconcile the pending launch.')
        receipt = _first_launch_receipt(runtime, draft, _native_field(created_run, 'run'))
        remember(run_receipt=receipt)
        _confirm_first_launch(adapter, draft, receipt, expected_pty=pane.get('pty_id'))
        return _publish_first_launch(records, attempt.saved, draft, receipt)
    except RoleProblem as error:
        if error.record is not None or error.outcome == 'failed':
            raise
        raise unknown(error.code, error.message) from None
    except (OSError, ValueError, st.StoreError, subprocess.TimeoutExpired):
        raise unknown('role_effect_unavailable', 'The first-launch Run effect or protected record could not be verified.') from None


class _RoleLaunch:
    def __init__(self, records, role, project, saved, effect_check=None):
        self.records, self.role, self.project = records, role, project
        self.saved, self.effect_check = saved, effect_check

    @contextlib.contextmanager
    def guard(self):
        from om_admin import Refusal

        with st.admission_lock(self.records.store):
            if self.effect_check:
                try:
                    self.effect_check()
                except Refusal as refused:
                    raise RoleProblem('held', refused.code, str(refused), refused=True) from None
            if self.records.get_locked(self.role, self.project, include_unstarted=True, strict=True) != self.saved:
                raise RoleProblem('held', 'role_record_changed', 'The protected role record changed before the effect.')
            yield

    def change(self, update, *, locked=False, create=None):
        def compare(current):
            if current != (self.saved if self.saved is not None else create):
                raise RoleProblem('held', 'role_record_changed', 'The protected role record changed during the attempt.')
            update(current)

        save = self.records.change_locked if locked else self.records.change
        self.saved = save(self.role, self.project, compare, create=create)

    def run_use_dispatched(self):
        """Record, inside the guard, that Run use is being sent: from here only a readback settles this attempt."""
        self.change(lambda row: row['pending'].update(run_use=True), locked=True)

    def remember_effect(self, **evidence):
        # A competing change must fence publication, even if the same pending attempt can keep its receipt.
        matched = False

        def remember(current):
            nonlocal matched
            matched = current == self.saved
            if (matched or (current.get('pending') == self.saved['pending']
                            and runtime_binding(current) == runtime_binding(self.saved))):
                current['pending'].update(evidence)

        saved = self.records.change(self.role, self.project, remember)
        if not matched:
            raise RoleProblem('unknown', 'role_record_changed', 'The protected role record changed after native dispatch.')
        self.saved = saved


def _launch_first_card_role(attempt, adapter, draft, words):
    from om_admin_fam_pod import _reply_runtime

    pending = _first_launch_attempt(adapter, 'switch', draft)

    @contextlib.contextmanager
    def create_guard():
        with attempt.guard():
            attempt.change(lambda row: row.update(pending=pending), locked=True,
                           create=dict(placement(attempt.role, attempt.project), state='unstarted')
                           if attempt.saved is None else None)
            yield

    @contextlib.contextmanager
    def run_guard():
        with attempt.guard():  # From here only the Run request itself settles this attempt.
            attempt.change(lambda row: row['pending'].update(run_dispatched=True), locked=True)
            yield

    created = _local_role_call(adapter, *words, write=True, guard=create_guard, launch=draft)
    if created.get('ok') is False and created.get('outage') is False and created.get('code') == 'invalid_argument':
        attempt.change(lambda row: row.update(pending=None))
        raise RoleProblem('held', 'role_create_refused', 'Orca refused to create the first role pane.')
    term = _native_field(created, 'terminal')
    handle = term.get('handle') if isinstance(term, dict) else None
    with _unsettled_role_effect():
        runtime = _reply_runtime(created)
        if not runtime or not isinstance(handle, str) or not HANDLE.fullmatch(handle):
            raise RoleProblem('unknown', 'role_create_unverified', 'Orca did not confirm creating the first pane.')
        draft.update(terminal=handle, incarnation=term.get('incarnationId'), orca_runtime=runtime)
        pane = {key: draft[key] for key in ('terminal', 'incarnation', 'orca_runtime', 'worktree')}
        if isinstance(term.get('ptyId'), str) and term['ptyId']:
            pane['pty_id'] = term['ptyId']
        attempt.remember_effect(runtime=runtime, pane=pane)
        if not _exact_role_pane(term, draft):
            raise RoleProblem('unknown', 'role_pane_unverified', 'Orca did not prove the created pane.')

    created_run = _local_role_call(adapter, 'orchestration', 'run-create', '--from', handle, '--objective',
                                   label(attempt.role, attempt.project), write=True, guard=run_guard)
    with _unsettled_role_effect():
        if _first_launch_refused(created_run) and _reply_runtime(created_run) in (None, draft['orca_runtime']):
            attempt.remember_effect(run_refused=True)
            raise RoleProblem('unknown', 'run_bind_failed', 'Orca did not bind a Run. Reconcile the pending launch.')
        request = created_run.get('run_request') if isinstance(created_run, dict) else None
        if isinstance(request, str) and UUID_RE.fullmatch(request):
            attempt.remember_effect(run_request=request)
        receipt = None
        with contextlib.suppress(RoleProblem):
            receipt = _first_launch_receipt(draft['orca_runtime'], draft, _native_field(created_run, 'run'))
        if receipt is not None:  # What reconcile needs if this stops before the role is published.
            attempt.remember_effect(run_receipt=receipt)
        run_id = _extract_run_id(created_run)
        if not run_id:
            raise RoleProblem('unknown', 'run_bind_failed', 'Orca did not confirm creating the first Run.')
        attempt.remember_effect(run=run_id)
        draft['run'] = run_id
        with attempt.guard():
            attempt.change(lambda row: row.update(draft), locked=True)
    return attempt.saved


def _wait_seat_ready(adapter, handle, *, deadline=None, max_ms: int = 15000) -> None:
    """Wait briefly for a newly started seat TUI to answer, bounded by any remaining recovery deadline."""
    wait_ms = max_ms
    if deadline is not None:
        remaining_ms = int((deadline - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            return
        wait_ms = min(max_ms, remaining_ms)
    with contextlib.suppress(OSError, ValueError, subprocess.TimeoutExpired):
        adapter.orca('terminal', 'wait', '--terminal', handle, '--for', 'tui-idle', '--timeout-ms', str(wait_ms),
                     '--environment', 'local', timeout=wait_ms / 1000 + 5)


def _launch_role(action, role, project, records, adapter, existing, place, route, *, card_check=None,
                 retained_session=None, outgoing_shell=None, outgoing_provider=None, cross_runtime=None,
                 effect_check=None, before_create=None,
                 vanished_running: bool = False, vanished_proved: bool = False, fresh_session: bool = False,
                 allow_forward_generation: bool = False, recovery: bool = False, listed_tab: bool = False,
                 deadline=None, operation_id=None, parked_lead_resume_missing: bool = False):
    from om_admin_fam_pod import _reply_runtime

    if existing.get('worktree') != place['worktree'] or existing.get('host') != 'local':
        raise RoleProblem('held', 'role_binding_unverified', 'The role binding does not identify its local reserved worktree.')
    if problem := _director_branch_problem(role, place, existing):
        raise RoleProblem('held', *problem)

    outgoing = action in ('switch', 'restart') or outgoing_shell is not None
    bring_back = retained_session is not None
    recorded_runtime = existing.get('orca_runtime') if action in ('resume', 'bring-back', 'restart') else None
    if action in ('resume', 'bring-back', 'restart') and (
            not isinstance(recorded_runtime, str) or not c.ORCA_RUNTIME_ID.fullmatch(recorded_runtime)):
        raise RoleProblem('held', 'run_runtime_unverified', 'The retained role lacks a proved Orca runtime.')
    boot = st.boot_id()
    prior_boot = existing.get('boot_id')
    confirmed_reboot = (bring_back and card_check is not None and prior_boot != boot
                        and UUID_RE.fullmatch(str(prior_boot)) and UUID_RE.fullmatch(boot))
    target_runtime = cross_runtime if cross_runtime is not None else (None if confirmed_reboot else recorded_runtime)
    absent_exit = None
    released = _saved_role_exit(existing)
    if action == 'switch' and prior_boot == boot:
        rows, target_runtime = _rebind_inventory(adapter)
        if existing.get('terminal') not in rows:
            # j3w1 or the provider closed the tab first: there is no pane to close, so prove that it is gone.
            absent_exit = {'kind': _absent_role_exit(adapter, existing, target_runtime), 'runtime': target_runtime,
                           'handle': existing['terminal'], 'absent': True}
            vanished_proved = released = True
    # A listed old tab needs the same exact exit readback as a bring-back card, through Run use.
    check_exit = bring_back or listed_tab or parked_lead_resume_missing
    snapshot = _retained_run(adapter, existing, runtime=target_runtime, outgoing=outgoing,
                             bring_back=check_exit and not outgoing, vanished_exit=vanished_running,
                             allow_forward_generation=allow_forward_generation or (bring_back and action != 'restart'),
                             released=released, allow_untagged_missing=parked_lead_resume_missing)
    runtime, binding = snapshot
    replace_run = binding is None
    if parked_lead_resume_missing and not replace_run:
        raise RoleProblem('held', 'run_binding_changed',
                          'The retained Run appeared on the second read; send the same request again.')
    if replace_run and action != 'reestablish':
        if role == 'lead' and existing.get('state') == 'parked':
            raise _parked_lead_run_problem(project, missing=True)
        raise RoleProblem('held', 'run_not_found', 'The retained Run is absent. Only reestablish can request a replacement.')

    def check_launch_workspace():
        if (confirmed_reboot or cross_runtime is not None or vanished_running or vanished_proved
                or parked_lead_resume_missing or (action == 'restart' and exit_proof is not None)):
            panes, tabs = _role_tabs(adapter, runtime, existing['worktree'])
            if panes or tabs:
                raise _rebind_hold('ambiguous', 'The reserved role workspace still has a listed pane or tab.')
        # A saved exit says nothing about a later resume elsewhere. Check even if Orca dropped
        # the old tab, both now and just before creation, never after the replacement starts.
        if prior_boot == boot and (action == 'bring-back' or vanished_running or vanished_proved
                                   or parked_lead_resume_missing or (action == 'restart' and exit_proof is not None)):
            if not _prove_session_absent(existing, shell=outgoing_shell):
                raise _rebind_hold('process_unverified',
                                   'The previous standing-role session or handle is not positively absent.')

    exit_proof = absent_exit
    check_launch_workspace()
    guard_check = card_check or effect_check
    attempt = _RoleLaunch(records, role, project, existing, guard_check)
    guard = attempt.guard if guard_check else None

    def remember(**evidence):
        attempt.change(lambda current: current['pending'].update(evidence))

    draft, words = _role_launch_spec(action, role, existing, place, route, retained_session=retained_session,
                                     fresh_session=fresh_session)
    pending_entry = {
        'kind': 'role_launch', 'action': action, 'runtime': runtime,
        'previous': runtime_binding(existing),
        'attempt': draft['status_nonce'], 'provider_session': draft['provider_session'], 'route': route,
    }
    if replace_run:
        pending_entry['replacing_run'] = existing['run']
    else:
        pending_entry.update(run=existing['run'], run_generation=binding[1])
        if bring_back:
            pending_entry.update(boot_id=draft['boot_id'], run_holder=binding[0])
    if recovery:
        # begun_recovery: a later pass of this Orca start may finish it, with the exit of the old pane proved here.
        pending_entry.update(recovery=True, vanished_exit=vanished_running)
    attempt.change(lambda current: current.update(pending=pending_entry))
    closed_here = False
    if outgoing and absent_exit is None:
        try:
            if action == 'restart':
                _verify_idle_seat_for_restart(adapter, runtime, existing, route, expected_provider=outgoing_provider)
            elif outgoing_shell is not None:
                show_reply = _local_role_call(adapter, 'terminal', 'show', '--terminal', existing['terminal'])
                show_pane = _native_field(show_reply, 'terminal')
                if (_reply_runtime(show_reply) != runtime or not _exact_role_pane(show_pane, existing)
                        or show_pane.get('connected') is not True):
                    raise RoleProblem('held', 'role_pane_unverified',
                                      'The recorded role pane changed before closing the idle shell.')
                pane_state, shell_now = _inspect_live_role_pane(adapter, runtime, show_pane, existing, route)
                if pane_state != 'shell_only' or shell_now != outgoing_shell:
                    raise RoleProblem('held', 'role_pane_changed',
                                      'The recorded shell pane changed before close.')
            exit_proof = _switch_exit(adapter, existing, runtime, remember, guard=guard)
        except RoleProblem as problem:
            if problem.outcome == 'held' and problem.code != 'terminal_still_live':
                attempt.change(lambda current: current.update(pending=None))
            raise
        closed_here = exit_proof['kind'] == 'terminal_close'
    if exit_proof is not None:
        remember(exit=exit_proof)

    def check_creation():
        nonlocal binding
        if before_create is not None:
            before_create()
        current = _retained_run(adapter, existing, runtime=runtime, bring_back=check_exit,
                                exit_proof=exit_proof, vanished_exit=vanished_running,
                                expected_generation=None if replace_run else (
                                    (binding[1], binding[1] + 1) if closed_here else binding[1]),
                                allow_untagged_missing=parked_lead_resume_missing)
        if current[1] != binding:
            # Closing the holder's own tab frees its Run, and Orca raises the generation by exactly one for it.
            freed = [(None, binding[1])] if outgoing and binding[0] == existing.get('terminal') else []
            if freed and closed_here:
                freed.append((None, binding[1] + 1))
            if current[1] not in freed:
                msg = ('The retained Run appeared before launch; send the same request again.'
                       if replace_run and parked_lead_resume_missing
                       else 'The Run holder or generation changed before pane creation.')
                raise RoleProblem('held', 'run_binding_changed', msg)
            binding = current[1]
        check_launch_workspace()
        return current

    def create_sent(locked):
        # From here a missing reply can hide a new pane. Save the Run binding just read with the same write.
        def mark(current):
            current['pending']['create_sent'] = time.time()
            if not replace_run:
                current['pending']['run_generation'] = binding[1]
                if bring_back:
                    current['pending']['run_holder'] = binding[0]
        attempt.change(mark, locked=locked)

    @contextlib.contextmanager
    def create_guard():
        nonlocal checked
        with attempt.guard():
            checked = check_creation()
            create_sent(True)
            yield

    try:
        checked = None if guard else check_creation()
        if not guard:
            create_sent(False)
        created = _local_role_call(adapter, *words, write=True, guard=create_guard if guard else None, launch=draft)
    except RoleProblem:
        if exit_proof is None or absent_exit is not None:
            attempt.change(lambda current: current.update(pending=None))
        raise
    term = _native_field(created, 'terminal')
    handle = term.get('handle') if isinstance(term, dict) else None
    if not isinstance(handle, str) or not HANDLE.fullmatch(handle):
        raise RoleProblem('unknown', 'role_create_unverified', 'Orca did not confirm pane creation. The attempt stays pending.')
    draft.update(terminal=handle, incarnation=term.get('incarnationId'), orca_runtime=_reply_runtime(created))
    pane_receipt = {key: draft[key] for key in ('terminal', 'incarnation', 'orca_runtime', 'worktree')}
    pane_receipt['create_claims'] = {key: term[key] for key in (*_ROLE_CREATE_CLAIMS, 'paneKey')
                                     if term.get(key) is not None}
    remember(pane=pane_receipt)
    if draft['orca_runtime'] != runtime or handle == existing.get('terminal'):
        raise RoleProblem('held', 'role_pane_unverified', 'Orca creation returned a different runtime or the prior handle.')
    attempt.change(lambda current: current.update(state='starting'))
    readback = _local_role_call(adapter, 'terminal', 'show', '--terminal', handle)
    if bring_back and readback.get('ok') is not True:
        raise _rebind_hold('native_unavailable', 'Orca did not answer the created pane readback.')
    pane = _native_field(readback, 'terminal')
    if (_reply_runtime(readback) != runtime or not _exact_role_pane(pane, draft)
            or pane.get('connected') is not True or pane.get('orphaned') is not False):
        raise RoleProblem('held', 'role_pane_unverified', 'Orca show did not prove a connected created pane on the retained runtime.')
    if not _role_create_claims_match(pane_receipt, pane):
        raise RoleProblem('held', 'role_pane_unverified', 'Orca create and show disagree on the pane identity.')
    draft['pane_key'] = pane['tabId'] + ':' + pane['leafId']
    if bring_back:
        pane_receipt = dict(pane_receipt, pane_key=pane['tabId'] + ':' + pane['leafId'])
        remember(pane=pane_receipt)
    if replace_run:
        draft['run'], draft['run_generation'] = _create_replacement_run(
            adapter, existing, draft, runtime, attempt.remember_effect, role=role, project=project, guard=guard,
            allow_untagged_missing=parked_lead_resume_missing, check_exit=check_exit,
        )
    else:
        draft['run'] = existing['run']
        if bring_back:
            settle_deadline = time.monotonic() + BRING_BACK_SETTLE_S
            if deadline is not None:
                settle_deadline = min(settle_deadline, deadline)
            if recovery:
                _wait_seat_ready(adapter, handle, deadline=settle_deadline)
            return _complete_bring_back(attempt, adapter, existing, draft, checked, allow_run_use=True,
                                        vanished_exit=vanished_running, settle=True,
                                        settle_deadline=settle_deadline, publish_action=action, operation_id=operation_id)
        draft['run_generation'] = _bind_run(adapter, existing, draft, checked, attempt.remember_effect, guard=guard,
                                            pane_key=draft['pane_key'] if listed_tab else None,
                                            exit_proof=exit_proof, vanished_exit=vanished_running)
    history_reason = (
        ('vanished_pane_reestablished' if fresh_session else 'vanished_pane_resumed')
        if vanished_running else None
    )
    with _unsettled_role_effect(), attempt.guard():
        _publish_role_launch(attempt, existing, draft, action, exit_proof=exit_proof, reason=history_reason)
    return attempt.saved


_ROLE_CREATE_CLAIMS = ('worktreePath', 'worktreeId', 'tabId', 'leafId', 'ptyId', 'executionHostId')


def _role_create_claims_match(receipt, pane):
    if not all(isinstance(pane.get(key), str) and pane[key] for key in ('tabId', 'leafId')):
        return False
    pane_key = pane['tabId'] + ':' + pane['leafId']
    claims = receipt.get('create_claims', {})
    return (isinstance(claims, dict)
            and all(key in (*_ROLE_CREATE_CLAIMS, 'paneKey')
                    and value == (pane_key if key == 'paneKey' else pane.get(key))
                    for key, value in claims.items())
            and pane.get('paneKey') in (None, pane_key)
            and receipt.get('pane_key', pane_key) == pane_key)


BRING_BACK_SETTLE_S = 15.0
BRING_BACK_SETTLE_POLL_S = 0.5


def _brought_back_pane_waiting(rows, existing, draft, pending_pane, route) -> bool:
    """True only when the single live pane is still the exact freshly created pane waiting for agentIdentity/process."""
    live = [pane for pane in rows.values() if pane.get('connected') and pane.get('worktreePath') == existing['worktree']]
    if len(live) != 1:
        return False
    pane = live[0]
    return (pane.get('executionHostId') == 'local'
            and pane.get('orphaned') is False
            and pane.get('handle') == draft.get('terminal')
            and pane.get('incarnationId') == draft.get('incarnation')
            and pane.get('agentIdentity') in (None, '', route['agent'])
            and _role_create_claims_match(pending_pane, pane))


def _complete_bring_back(attempt, adapter, existing, draft, snapshot=None, *, allow_run_use,
                         vanished_exit=False, settle=False,
                         settle_s=BRING_BACK_SETTLE_S, settle_poll_s=BRING_BACK_SETTLE_POLL_S,
                         settle_deadline=None, publish_action: str = 'bring-back', operation_id=None):
    pending = attempt.saved['pending']
    runtime = pending['runtime']
    route = draft['requested_route']
    expected = draft['terminal'], pending['run_generation'] + 1
    dispatched = pending.get('run_use') is True
    pending_exit = pending.get('exit')
    if not dispatched and not allow_run_use:
        raise _rebind_hold('run_not_dispatched', 'Run use was not dispatched for this bring-back. The saved pane stays '
                           'pending. The recovery finishes only a start it began itself; finish any other with '
                           'reconcile apply.')
    with _unsettled_role_effect() if dispatched else contextlib.nullcontext():
        if dispatched or not settle or settle_s <= 0:
            pane, instance, process = _brought_back_provider(adapter, runtime, existing, draft, route,
                                                             exit_proof=pending_exit, vanished_exit=vanished_exit)
        else:
            deadline = settle_deadline if settle_deadline is not None else time.monotonic() + float(settle_s)
            while True:
                seen_rows = []
                try:
                    pane, instance, process = _brought_back_provider(
                        adapter, runtime, existing, draft, route,
                        exit_proof=pending_exit, vanished_exit=vanished_exit, _rows_out=seen_rows,
                    )
                    break
                except RoleProblem as problem:
                    if (problem.code not in ('rebind_pane_unverified', 'rebind_process_unverified')
                            or not seen_rows
                            or not _brought_back_pane_waiting(seen_rows[-1], existing, draft, pending['pane'], route)):
                        raise
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise
                    time.sleep(min(float(settle_poll_s), left))
        pane_key = pane['tabId'] + ':' + pane['leafId']
        if not _role_create_claims_match(pending['pane'], pane):
            raise _rebind_hold('pane_changed', 'The resumed pane does not match the creation receipt.')

    if not dispatched:
        if snapshot is None:
            snapshot = _retained_run(adapter, existing, runtime=runtime, replacement=draft, bring_back=True,
                                     exit_proof=pending_exit, vanished_exit=vanished_exit,
                                     expected_generation=pending['run_generation'])
        if snapshot[1] != (pending['run_holder'], pending['run_generation']):
            raise _rebind_hold('run_conflict', 'The retained Run changed since the bring-back began.')
        _bind_run(adapter, existing, draft, snapshot, attempt.remember_effect, guard=attempt.guard,
                  dispatching=attempt.run_use_dispatched, pane_key=pane_key, exit_proof=pending_exit, vanished_exit=vanished_exit)

    with _unsettled_role_effect():
        if _brought_back_provider(adapter, runtime, existing, draft, route,
                                  exit_proof=pending_exit, vanished_exit=vanished_exit) != (pane, instance, process):
            raise _rebind_hold('pane_changed', 'The resumed provider or pane changed during Run use.')
        draft.update(run_generation=expected[1], pane_key=pane_key, provider_process=process, route_observation=time.time(),
                     session_observation={'id': draft['provider_session'], 'source': 'provider_process',
                                          'terminal': expected[0], 'incarnation': draft['incarnation']})
        with attempt.guard():
            rows, _ = _rebind_inventory(adapter, runtime)
            if _rebind_pane(rows, existing) != pane:
                raise _rebind_hold('pane_changed', 'The resumed pane changed before publication.')
            _confirm_role_run(adapter, runtime, draft['run'], expected, pane_key)
            _publish_role_launch(attempt, existing, draft, publish_action,
                                 exit_proof=pending_exit or existing.get('exit_proof'),
                                 reason='vanished_pane_resumed' if vanished_exit else None, operation_id=operation_id)
    return attempt.saved


def _publish_role_launch(attempt, existing, draft, action, *, exit_proof=None, reason=None, operation_id=None):
    def publish(current):
        if current.get('provider_session') != draft['provider_session']:
            current.pop('session_observation', None)
        current.update(draft)
        current.pop('exit_proof', None)
        current.pop('lead_mail_hook_missing', None)
        if action == 'bring-back' or exit_proof is not None:
            history = current.setdefault('runtime_history', [])
            history.append({'prior': runtime_binding(existing), 'kind': action, 'observed_at': time.time(),
                            **({'operation': operation_id} if operation_id is not None else {}),
                            **({'reason': reason} if reason is not None else {}),
                            **({'exit': exit_proof} if exit_proof is not None else {})})
            del history[:-16]
        elif action == 'reestablish' and existing.get('run') != draft.get('run'):
            history = current.setdefault('runtime_history', [])
            history.append({'kind': action, 'reason': 'replaced_missing_run', 'observed_at': time.time(),
                            'previous': runtime_binding(existing), 'current': runtime_binding(current)})
            del history[:-16]

    attempt.change(publish, locked=True)


def _role_launch_spec(action, role, existing, place, route, *, retained_session=None, fresh_session=False):
    session_id = (str(uuid.uuid4()) if fresh_session else
                  retained_session or (existing.get('provider_session') if existing and action in ('resume', 'bring-back')
                  and admitted_route(existing)['agent'] == route['agent'] else None) or str(uuid.uuid4()))
    draft = _role_launch_record(action, existing, place, route, session_id, uuid.uuid4().hex)
    return draft, ('terminal', 'create', '--worktree', 'path:' + place['worktree'],
                   '--title', launch_title(draft), '--command', _role_launch_command(draft, prepare=True))


def _role_launch_command(draft, *, environment=None, remove_env=(), prepare=False):
    projection = provider_launch_projection(draft)
    env = {**(environment or {}), **role_browser_env(draft['role'])}
    if projection['route']['agent'] == 'codex' and draft.get('status_nonce'):
        env[ROLE_LAUNCH_NONCE] = draft['status_nonce']
    env_prefix = ['/usr/bin/env', *(arg for key in (*projection['remove_env'], *remove_env) for arg in ('-u', key)),
                  *(key + '=' + value for key, value in env.items())]
    argv = provider_argv(draft)
    if not prepare:
        argv += _lead_trust_args(draft)
    return shlex.join([*env_prefix, *argv])


def _role_launch_record(action, existing, place, route, session_id, nonce):
    resumed = existing and action in ('resume', 'bring-back', 'restart') and existing.get('provider_session') == session_id
    return {
        'schema': SCHEMA,
        **place,
        'state': 'running',
        'requested_route': route,
        'effective_route': route,
        'provider_session': session_id,
        'provider_process': None,
        'requested_provider_session': session_id,
        'status_nonce': nonce,
        'host': 'local',
        'boot_id': st.boot_id(),
        'session_reuse': {'mode': 'resumed', 'session': session_id} if resumed else {'mode': 'started'},
        'route_observation': time.time(),
        'pending': None,
    }


# ---------- Capability family tables & admin hooks (replaces om_admin_fam_roles) ----------

def label(role: str, project: str | None = None) -> str:
    role, project = identity(role, project)
    return 'Director' if role == 'director' else f'{project} lead'


def guide(role: str) -> str:
    return str(c.ETC / 'roles' / (role + '.md'))


def _route(value) -> dict | None:
    if not isinstance(value, dict):
        return None
    agent, model, effort = value.get('agent'), value.get('model'), value.get('effort')
    if (agent in (*SUPPORTED_AGENTS, 'hermes') and isinstance(model, str) and MODEL_NAME.fullmatch(model)
            and effort in FOOTER_EFFORTS):
        out = {'agent': agent, 'model': model, 'effort': effort}
        if agent == 'hermes' and isinstance(value.get('provider'), str):
            out['provider'] = value['provider']
        return out
    return None


def _stamp(value) -> float | None:
    import datetime
    if type(value) in (int, float) and math.isfinite(value):
        return float(value)
    if isinstance(value, str):
        try:
            return datetime.datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
        except ValueError:
            return None
    return None


def check_args(cap, args: dict, ctx=None) -> dict:
    from om_admin_capabilities import Field, Invalid, check_field
    ctx = ctx or {}
    cap_id = getattr(cap, 'id', None) if not isinstance(cap, str) else cap
    if cap_id == 'dev.roles.switch':
        if set(args) != {'targets'}:
            raise Invalid('role', 'A switch names its exact role targets.')
        identities = set()
        for target in args['targets']:
            choice = {k: target[k] for k in OPTION_KEYS if k in target}
            if 'action' in target and (target['action'] not in ('bring-back', 'restart') or choice):
                raise Invalid('role', 'Explicit switch target actions are bring-back and restart, without route overrides.')
            check_args(None, {k: v for k, v in target.items() if k != 'action' and k not in choice}, ctx)
            key = identity(target['role'], target.get('project'))
            if key[0] not in CHOICE_ROLES or key in identities:
                raise Invalid('role', 'Each switch target must be a distinct active role.')
            identities.add(key)
            if _refuses_lead_agent(key[0], choice.get('agent')):
                raise Invalid('lead_agent', LEAD_AGENT_REFUSAL)
            if 'agent' in choice and not {'model', 'effort'} <= set(choice):
                raise Invalid('role', 'A provider choice needs its model and effort.')
            for name, choices in (('agent', om_agents.AGENTS), ('effort', FOOTER_EFFORTS)):
                if name in choice:
                    check_field(name, Field('choice', choices=choices), choice[name], ctx)
            if 'model' in choice and (not isinstance(choice['model'], str) or not MODEL_NAME.fullmatch(choice['model'])):
                raise Invalid('format', 'model has an invalid format.')
        return dict(args)
    if cap_id == 'dev.roles.park_idle':
        if set(args) != {'project'}:
            raise Invalid('role', 'Idle parking accepts only the exact registered project.')
        return check_args(None, {'role': 'lead', **args}, ctx)
    try:
        role, project = identity(args.get('role'), args.get('project'))
    except ValueError:
        raise Invalid('role', 'Expected director without project, or lead with a registered project.') from None
    if (role == 'director' and 'project' in args) or project not in ctx.get('projects', ()):
        raise Invalid('role', 'Use the one Director in os, or a lead in an exact registered project.')
    options = set(args) & {'model', 'effort', 'agent'}
    if _refuses_lead_agent(role, args.get('agent')):
        raise Invalid('lead_agent', LEAD_AGENT_REFUSAL)
    if options and (role not in CHOICE_ROLES or cap_id not in
                    ('dev.roles.start', 'dev.roles.resume', 'dev.roles.reestablish')):
        raise Invalid('role', 'Per-session model/effort options are only for lead or director start, resume or reestablish.')
    if 'agent' in options and (role != 'lead' or cap_id == 'dev.roles.start'
                               or not {'model', 'effort'} <= options):
        raise Invalid('role', 'A provider choice (agent) is only for a lead resume or reestablish, with model and effort.')
    handoff = set(args) & {'handoff'}
    if handoff and (role != 'director' or cap_id != 'dev.roles.start'):
        raise Invalid('role', 'A handoff file is only for a Director start.')
    if handoff and (not isinstance(args['handoff'], str) or not HANDOFF_NAME.fullmatch(args['handoff'])):
        raise Invalid('role', 'A handoff is one bare HANDOFF-YYYYMMDD-HHMM.md file name.')
    base = {'role'} if role == 'director' else {'role', 'project'}
    if set(args) != base | options | handoff:
        raise Invalid('role', 'Unexpected role arguments.')
    return dict(args)


def binding_generation(store, capability: str, args=None) -> int:
    """Count of positive role-binding endings for admission deduplication (#217)."""
    mutations = {'dev.roles.' + action for action in ACTIONS if action not in ('status', 'reconcile')}
    if capability not in mutations | {'dev.roles.park_idle'} or not isinstance(args, dict):
        return 0
    try:
        role, project = identity('lead' if capability == 'dev.roles.park_idle' else args.get('role'), args.get('project'))
        row = RoleRecords(store).get(role, project)
    except Exception:
        return 0
    return positive_ends(row) if isinstance(row, dict) else 0


def positive_ends(row: dict | None) -> int:
    if not isinstance(row, dict):
        return 0
    val = row.get('positive_ends')
    return val if type(val) is int and val >= 0 else 0


def switch_card_binding(row: dict | None, *, action=None) -> dict | None:
    if row is None:
        return None
    return {'generation': positive_ends(row), 'binding': st.digest({
        'identity': proof_binding(row), 'route': row.get('requested_route'), 'state': row['state'],
        'pending': row.get('pending'), 'exit': row.get('exit_proof'), 'operation': row.get('operation'),
        **({key: row.get(key) for key in ('effective_route', 'run_generation', 'session_observation', 'requested_provider_session')}
           if action in ('bring-back', 'restart') else {}),
    })}


@dataclass
class SettlementDecision:
    classification: str
    action: str
    outcome: str
    code: str
    target: dict | None
    binding: str
    allowed: bool = True
    requested_outcome: str = 'failed'


def classify_settlement(operation: dict, facts: dict, requested_outcome: str, phase: str) -> SettlementDecision:
    op = operation
    receipt = op.get('settlement') or {}
    valid_receipt = (receipt.get('schema') == 'ce-settlement/v1' and receipt.get('operation') == op.get('id')
                     and (op.get('resolved') or {}).get('by') is not None)

    def decision(cls, act, out, why, *, permit=True):
        material = dict(operation=st.digest(op), requested=requested_outcome, classification=cls,
                        action=act, target=None)
        return SettlementDecision(cls, act, out, why, None, st.digest(material), permit, requested_outcome)

    if requested_outcome not in ('succeeded', 'failed'):
        return decision('unverifiable', 'refuse', 'refused', 'settlement_outcome_invalid', permit=False)
    if phase != 'preview' and not facts.get('caller_authorized'):
        return decision('unverifiable', 'refuse', 'refused', 'settlement_not_authorized', permit=False)
    if valid_receipt and receipt.get('phase') == 'complete' and receipt.get('kind') != 'classification':
        if receipt.get('requested_outcome') != requested_outcome:
            return decision('already_settled', 'refuse', 'refused', 'settlement_outcome_conflict', permit=False)
        return decision('already_settled', 'return_receipt', receipt['result']['outcome'], 'settlement_already_recorded')
    classification = 'cancelled_or_advanced' if op.get('cancel') else 'ordinary_unknown'
    if op.get('state') != 'unknown':
        return decision(classification, 'refuse', 'refused', 'settlement_state_not_unknown', permit=False)
    return decision(classification, 'resolve_without_role', requested_outcome, 'settlement_owner_resolved')


def _settlement_info(receipt):
    if not receipt or receipt.get('kind') == 'resolution':
        return None
    return {key: receipt.get(key) for key in ('id', 'phase', 'requested_outcome', 'original_class',
            'observed_class', 'target', 'last_confirmed_step')}


def _settlement_snapshot_state(provenance: str) -> str:
    return ('confirmed_current' if provenance in ('write_ack', 'readback') else
            'last_confirmed' if provenance == 'earlier_snapshot' else 'unavailable')


def _settlement_view(op, *, snapshot_state: str):
    if op is None:
        return None
    return {'id': op['id'], 'capability': op['capability'], 'class': op.get('class'), 'state': op['state'],
            'updated_at': op.get('updated_at'), 'snapshot_state': snapshot_state}


def _settlement_result(admin, op, decision: SettlementDecision, *, outcome=None, receipt=None, code=None,
                       snapshot_state: str) -> dict:
    result_outcome = outcome or decision.outcome
    reason_code = code or decision.code
    ident = (op or {}).get('id')
    requested = (receipt or {}).get('requested_outcome') or decision.requested_outcome
    command = ('sudo omctl host admin resolve ' + ident + ' ' + requested + ' apply') if (
        ident and requested in ('succeeded', 'failed')) else None
    instruction = None
    if result_outcome == 'preview':
        instruction = 'run `' + command + '` to apply this displayed class and consequence' if command else None
    elif result_outcome == 'pending':
        instruction = 'read the recorded phase, then retry the same owner command; no provider input is replayed'
    elif result_outcome == 'refused':
        if ident and reason_code in ('settlement_selection_changed', 'settlement_busy') and requested in ('succeeded', 'failed'):
            instruction = 'inspect this exact operation; no settlement was admitted'
        else:
            instruction = 'inspect this exact operation; no settlement was admitted' if command else None
    else:
        command = None
    if reason_code == 'settlement_selection_changed' and ident and requested in ('succeeded', 'failed'):
        command = 'sudo omctl host admin resolve ' + ident + ' ' + requested
        instruction = 'read a fresh preview before another apply'
    view = _settlement_view(op, snapshot_state=snapshot_state)
    messages = {
        'settlement_owner_resolved': 'Owner outcome recorded; no role was restored.',
        'settlement_already_recorded': 'The matching settlement was already recorded; no action was repeated.',
        'settlement_selection_changed': 'The class, action or target changed after preview; nothing was changed.',
        'settlement_busy': 'Settlement ownership or the leaf lock is busy; the requested write was refused.',
        'settlement_state_not_unknown': 'Only UNKNOWN outcomes are ordinarily resolved; this state is not eligible.',
        'settlement_publication_pending': 'The settlement is recorded; public status publication remains pending.',
        'settlement_durability_unconfirmed': 'Write acknowledgement is unconfirmed; inspect protected readback.',
    }
    result = {
        'outcome': result_outcome,
        'op': view,
        'class': decision.classification,
        'role_restored': False,
        'reason': {
            'code': reason_code,
            'message': messages.get(reason_code, reason_code.replace('_', ' ') + '; no new action was admitted.'),
            'binding': decision.binding,
            'action': decision.action,
            'next_command': command,
            'next_instruction': instruction,
        },
        'settlement': _settlement_info(receipt),
    }
    if result_outcome == 'preview':
        result['reason']['message'] = {
            'resolve_without_role': 'Check the native state first; would record the owner outcome and restore no role.',
        }.get(decision.action, 'Would return the matching recorded settlement without repeating an action.')
    st.canonical(result)
    return result


def preview_settlement(admin, op_id: str, requested: str) -> dict:
    try:
        op = admin.store.read(op_id)
        decision = classify_settlement(op, {'caller_authorized': False}, requested, 'preview')
        if decision.action == 'return_receipt':
            result = dict(op['settlement']['result'])
            result['reason'] = dict(result['reason'], binding=decision.binding, action=decision.action,
                                    code='settlement_already_recorded', next_command=None, next_instruction=None)
            result['op'] = _settlement_view(op, snapshot_state='confirmed_current')
            return result
        return _settlement_result(admin, op, decision, outcome='preview' if decision.allowed else 'refused',
                                  snapshot_state='confirmed_current')
    except Exception:
        decision = SettlementDecision('unverifiable', 'refuse', 'refused', 'settlement_binding_changed', None, '')
        return _settlement_result(admin, None, decision, snapshot_state='unavailable')


def apply_settlement(admin, op_id: str, requested: str, who: dict, evidence: str = '',
                     *, expected=None, guard=None) -> dict:
    from om_admin_fam_pod import exclusive
    import om_admin
    current = None
    receipt = None
    decision = SettlementDecision('unverifiable', 'refuse', 'refused', 'settlement_binding_changed', None, '')
    committed, write_attempted, active_txid = False, False, None
    current_provenance = 'unavailable'
    facts = {'caller_authorized': isinstance(who, dict) and isinstance(who.get('kind'), str) and bool(who['kind'])}

    def attempting_write():
        nonlocal write_attempted, current_provenance
        write_attempted = True
        current_provenance = 'earlier_snapshot' if current is not None else 'unavailable'

    try:
        if expected is None:
            preview = preview_settlement(admin, op_id, requested)
            if preview['outcome'] == 'refused':
                return preview
            expected = preview['reason']['binding']
        current = admin.store.read(op_id)
        current_provenance = 'readback'
        with exclusive(admin, op_id) as own:
            if not own:
                decision = SettlementDecision('unverifiable', 'refuse', 'refused', 'settlement_busy', None, expected,
                                              requested_outcome=requested)
                return _settlement_result(admin, current, decision,
                                          snapshot_state=_settlement_snapshot_state(current_provenance))
            current = admin.store.read(op_id)
            decision = classify_settlement(current, facts, requested, 'apply')
            current_provenance = 'readback'
            receipt = current.get('settlement') if decision.action == 'return_receipt' else None
            if decision.binding != expected:
                return _settlement_result(admin, current, decision, outcome='refused', receipt=receipt,
                                          code='settlement_selection_changed',
                                          snapshot_state=_settlement_snapshot_state(current_provenance))
            if not decision.allowed:
                return _settlement_result(admin, current, decision, outcome='refused', receipt=receipt,
                                          snapshot_state=_settlement_snapshot_state(current_provenance))
            if decision.action == 'return_receipt':
                admin._settlement_confirm(current)
                result = dict(receipt['result'])
                result['reason'] = dict(result['reason'], code='settlement_already_recorded', next_command=None, next_instruction=None)
                result['op'] = _settlement_view(current, snapshot_state=_settlement_snapshot_state(current_provenance))
                try:
                    admin.store.publish()
                except Exception:
                    return _settlement_result(admin, current, decision, outcome='pending', receipt=receipt,
                                              code='settlement_publication_pending',
                                              snapshot_state=_settlement_snapshot_state(current_provenance))
                return result

            def fence(latest):
                if st.canonical(admin.store.read(op_id)) != st.canonical(latest):
                    raise om_admin.Refusal('settlement_binding_changed', 'The operation changed before its leaf.')
                final = classify_settlement(latest, facts, requested, 'apply')
                if final.binding != decision.binding:
                    raise om_admin.Refusal('settlement_selection_changed', 'The settlement decision changed at the leaf.')
                if not final.allowed:
                    raise om_admin.Refusal(final.code, 'The consuming settlement proof was refused.')

            txid = 'settle-' + hashlib.sha256((op_id + decision.binding + requested).encode()).hexdigest()[:24]
            active_txid = txid
            receipt = dict(schema='ce-settlement/v1', id=txid, operation=op_id, requested_outcome=requested,
                           original_class=decision.classification, observed_class=None, target=None,
                           phase='complete', kind='resolution', last_confirmed_step='resolution', transition=None,
                           before_guard=None)
            receipt['result'] = _settlement_result(admin, dict(current, state=decision.outcome), decision,
                                                   receipt=receipt, outcome=decision.outcome, code=decision.code,
                                                   snapshot_state='last_confirmed')

            def record(latest):
                fence(latest)
                if guard is not None:
                    guard()
                verdict = 'Owner settlement: ' + decision.outcome
                latest.update(state=decision.outcome, settlement=receipt,
                              verdict=verdict,
                              resolved=dict(by=who.get('kind'), session=who.get('session'), evidence=str(evidence)[:2000],
                                            at=c.iso_now().isoformat()))
                if decision.outcome in st.REASON_REQUIRED_STATES:
                    st.record_failure(latest, decision.code or 'owner_settled_failed',
                                      str(evidence).strip() or verdict, verdict=verdict)

            current = admin._settlement_update(current, record, before_write=attempting_write)
            current_provenance = 'write_ack'
            write_attempted = False
            committed = True
            try:
                admin.start_waiting()
                admin.store.publish()
            except Exception:
                return _settlement_result(admin, current, decision, outcome='pending', receipt=receipt,
                                          code='settlement_publication_pending',
                                          snapshot_state=_settlement_snapshot_state(current_provenance))
            return _settlement_result(admin, current, decision, receipt=receipt,
                                      snapshot_state=_settlement_snapshot_state(current_provenance))
    except Exception as error:
        current_provenance = 'earlier_snapshot' if current is not None else 'unavailable'
        try:
            latest = admin.store.read(op_id)
            observed = latest.get('settlement') or {}
            if (observed.get('schema') == 'ce-settlement/v1' and observed.get('operation') == op_id
                    and observed.get('id') == active_txid):
                current, receipt, committed = latest, observed, True
                current_provenance = 'readback'
            elif not committed and not write_attempted and latest.get('id') == op_id:
                current, current_provenance = latest, 'readback'
        except Exception:
            pass
        if committed or write_attempted:
            return _settlement_result(admin, current, decision, outcome='pending', receipt=receipt,
                                      code='settlement_durability_unconfirmed',
                                      snapshot_state=_settlement_snapshot_state(current_provenance))
        code = getattr(error, 'code', 'settlement_binding_changed')
        if isinstance(error, BlockingIOError):
            code = 'settlement_busy'
        if code not in ('settlement_selection_changed', 'settlement_binding_changed', 'settlement_busy'):
            code = 'settlement_binding_changed'
        return _settlement_result(admin, current, decision, outcome='refused', code=code,
                                  snapshot_state=_settlement_snapshot_state(current_provenance))


def _binding_result(op: dict):
    args, result = op.get('args'), op.get('role_result')
    if not isinstance(args, dict) or not isinstance(result, dict) or result.get('schema') != 'ce-role-result/v1':
        return None
    action = op['capability'].removeprefix('dev.roles.')
    if action == 'park_idle':
        if set(args) != {'project'}:
            return None
        role, action = 'lead', 'park'
    else:
        role = args.get('role')
    try:
        key = identity(role, args.get('project'))
    except RecordError:
        return None
    row = result.get('record')
    if (result.get('action') == action and (result.get('role'), result.get('project')) == key
            and isinstance(row, dict) and (row.get('role'), row.get('project')) == key and not row.get('pending')):
        return key, result, row
    return None


def _transition_at(op: dict, *states: str) -> float | None:
    history = op.get('history')
    if not isinstance(history, list):
        return None
    return next((_stamp(entry.get('at')) for entry in reversed(history)
                 if isinstance(entry, dict) and entry.get('state') in states), None)


def _generation(row: dict) -> int | None:
    generation = row.get('positive_ends')
    return generation if type(generation) is int and generation >= 0 else None


def _verified_binding(op: dict):
    try:
        if (op.get('capability') not in WITNESSES or op.get('state') not in ('succeeded', 'completed-after-cancel')
                or not st.OP_ID.fullmatch(str(op.get('id')))):
            return None
        bound = _binding_result(op)
        if bound is None:
            return None
        key, result, row = bound
        route = _route(row.get('effective_route'))
        place = placement(*key)
        if (result.get('outcome') != 'succeeded' or row.get('state') not in ('running', 'parked')
                or route is None or not row.get('provider_session')
                or (route['agent'] != 'codex' and not row.get('provider_process'))
                or row.get('exit_proof') or row.get('worktree') != place['worktree']
                or row.get('branch') != place['branch']):
            return None
        if not HANDLE.fullmatch(str(row.get('terminal'))) or not RUN.fullmatch(str(row.get('run'))):
            return None
        if not isinstance(row.get('incarnation'), str) or not 0 < len(row['incarnation']) <= 200:
            return None
        observed = row.get('route_observation')
        if result['action'] == 'status':
            proof = result.get('proof')
            expected = proof_binding(row)
            physical = proof.get('worktree_identity') if isinstance(proof, dict) else None
            if (result.get('native_state') != 'live' or not isinstance(proof, dict)
                    or set(proof) != set(expected) or not isinstance(physical, list) or len(physical) != 3
                    or any(not isinstance(pair, list) or len(pair) != 2 or any(type(n) is not int or n < 0 for n in pair)
                           or not pair[1] for pair in physical)
                    or any(proof[name] != value for name, value in expected.items() if name != 'worktree_identity')):
                return None
            observed = result.get('observed_at')
        start = _stamp(op.get('created_at'))
        end = _transition_at(op, op['state'])
        if (start is None or end is None or type(observed) not in (int, float) or not math.isfinite(observed)
                or not start <= observed <= end):
            return None
        exited = set()
        for entry in row.get('runtime_history', ()):
            if isinstance(entry, dict) and isinstance(entry.get('prior'), dict):
                prior = entry['prior']
                obs = entry.get('observed_at')
                if (type(obs) in (int, float) and obs <= observed
                        and prior.get('terminal') and prior.get('incarnation')):
                    exited.add((prior['terminal'], prior['incarnation']))
        return key, {
            'operation': op['id'], 'started': start, 'observed_at': observed,
            'generation': _generation(row), 'terminal': row['terminal'],
            'incarnation': row['incarnation'], 'run': row['run'],
            'exited': exited, 'digest': st.digest(op),
        }
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None


def superseding_bindings(operations, instance) -> dict:
    """Index existing receipts once per administrator reconcile pass."""
    witnesses = {}
    for op in operations:
        binding = _verified_binding(op) if op.get('store_instance') == instance else None
        if binding is not None:
            key, proof = binding
            witnesses.setdefault(key, []).append(proof)
    for proofs in witnesses.values():
        proofs.sort(key=lambda proof: (proof['observed_at'], proof['operation']), reverse=True)
    return witnesses


def settle_superseded(store, op: dict, witnesses=None, **_kw) -> dict:
    """Record supersession of a single-role UNKNOWN under the existing operation lock."""
    if not isinstance(witnesses, dict) or op.get('state') != 'unknown' or op.get('capability') not in SUPERSEDABLE:
        return op
    bound = _binding_result(op)
    unknown_at = _transition_at(op, 'unknown')
    if bound is None or unknown_at is None:
        return op
    key, result, row = bound
    prior = row.get('incarnation')
    intent = row.get('action_intent') or {}
    if (result.get('outcome') != 'unknown' or row.get('host') != 'local'
            or not isinstance(prior, str) or not 0 < len(prior) <= 200
            or not HANDLE.fullmatch(str(row.get('terminal')))
            or not isinstance(intent, dict)
            or (intent.get('operation') == op['id'] and intent.get('effect') in ('worktree_create', 'agent_launch'))):
        return op
    generation = _generation(row)

    def later(candidate):
        after = candidate['generation']
        if candidate['started'] <= unknown_at or (after is not None and generation is not None and after < generation):
            return False
        return (after is not None and generation is not None and after > generation
                or candidate['incarnation'] != prior and (row['terminal'], prior) in candidate['exited'])

    proof = next((candidate for candidate in witnesses.get(key, ()) if later(candidate)), None)
    if proof is None:
        return op

    def finish(current):
        later_op = store.read(proof['operation'])
        if (current != op or store.foreign() or store.state().get('mode') != 'normal'
                or current.get('store_instance') != store.meta().get('instance')
                or later_op.get('store_instance') != current.get('store_instance')
                or _verified_binding(later_op) != (key, proof)):
            raise RecordError('The supersession evidence changed before settlement.')
        receipt = {name: value for name, value in proof.items() if name not in ('started', 'exited')}
        verdict = 'superseded: ' + later_op['id'] + ' verified a later binding of the same role; never replayed'
        current.update(
            state='failed',
            role_supersession=dict(receipt, role=key[0], project=key[1],
                                   prior_incarnation=prior, prior_generation=generation),
            verdict=verdict,
        )
        st.record_failure(current, 'role_superseded', verdict, verdict=verdict)

    try:
        return store.update(op['id'], finish)
    except (OSError, AttributeError, KeyError, TypeError, ValueError, st.StoreError):
        return op



def _reconcile_key(op: dict):
    """(role, project) a dev.roles.reconcile names with exactly its base arguments, else None (#649). An old
    reconcile that named anything more (a Director branch) also changed something else, so it never qualifies."""
    args = op.get('args')
    if not isinstance(args, dict):
        return None
    role = args.get('role')
    if set(args) != ({'role'} if role == 'director' else {'role', 'project'}):
        return None
    try:
        return identity(role, args.get('project'))
    except RecordError:
        return None


def _verified_live_reconcile(op: dict):
    """The root-side reconcile front's own positive result: this succeeded dev.roles.reconcile found the role's
    recorded terminal live in Orca (`reconciled_live`), observed within the operation's own run (#649)."""
    try:
        if (op.get('capability') != 'dev.roles.reconcile' or op.get('state') != 'succeeded'
                or not st.OP_ID.fullmatch(str(op.get('id')))):
            return None
        key, result = _reconcile_key(op), op.get('role_result')
        if key is None or not isinstance(result, dict):
            return None
        row = result.get('record')
        if (result.get('ok') is not True or result.get('outcome') != 'succeeded' or result.get('action') != 'reconcile'
                or result.get('code') != 'reconciled_live' or result.get('native_state') != 'live'
                or (result.get('role'), result.get('project')) != key
                or not isinstance(row, dict) or (row.get('role'), row.get('project')) != key
                or row.get('state') != 'running' or not HANDLE.fullmatch(str(row.get('terminal')))):
            return None
        start, end, observed = _stamp(op.get('created_at')), _transition_at(op, 'succeeded'), result.get('observed_at')
        if (start is None or end is None or type(observed) not in (int, float) or not math.isfinite(observed)
                or not start <= observed <= end):
            return None
        return key, {'operation': op['id'], 'started': start, 'observed_at': observed,
                     'terminal': row['terminal'], 'run': row.get('run'), 'digest': st.digest(op)}
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None


def reconcile_verifications(operations, instance) -> dict:
    """Index the verified-live reconciles once per administrator reconcile pass, newest first (#649)."""
    found = {}
    for op in operations:
        verified = _verified_live_reconcile(op) if op.get('store_instance') == instance else None
        if verified is not None:
            found.setdefault(verified[0], []).append(verified[1])
    for proofs in found.values():
        proofs.sort(key=lambda proof: (proof['started'], proof['operation']), reverse=True)
    return found


def settle_reconcile_verified(store, op: dict, verifications=None, **_kw) -> dict:
    """Settle an UNKNOWN dev.roles.reconcile when a LATER dev.roles.reconcile of the same role, started after this
    one went unknown, verified that role live (#649). Only the root-side front writes that result into the store;
    no caller's words, mail or card count. A reconcile touches only that role's record, which the later one read
    back as running and live, so nothing else is claimed. The record ends `failed` (its own outcome stays unproved,
    and a new reconcile is never answered with it). Its verdict becomes "settled: later reconcile ... healthy; never
    replayed", the original verdict is kept only in `role_reconcile_verified.unknown_verdict`, and the receipt names
    the proof; it runs no role action and asks for no card. Every other UNKNOWN keeps the admin.resolve or SSH route."""
    if (not isinstance(verifications, dict) or op.get('state') != 'unknown'
            or op.get('capability') != 'dev.roles.reconcile' or op.get('steps') or op.get('cancel')):
        return op
    key, unknown_at = _reconcile_key(op), _transition_at(op, 'unknown')
    if key is None or unknown_at is None:
        return op
    proof = next((candidate for candidate in verifications.get(key, ())
                  if candidate['started'] > unknown_at and candidate['operation'] != op['id']), None)
    if proof is None:
        return op

    def finish(current):
        later_op = store.read(proof['operation'])
        if (current != op or store.foreign() or store.state().get('mode') != 'normal'
                or current.get('store_instance') != store.meta().get('instance')
                or later_op.get('store_instance') != current.get('store_instance')
                or _verified_live_reconcile(later_op) != (key, proof)):
            raise RecordError('The reconcile evidence changed before settlement.')
        receipt = dict({name: value for name, value in proof.items() if name != 'started'}, role=key[0],
                       project=key[1], unknown_verdict=current.get('verdict'))
        verdict = ('settled: later reconcile ' + proof['operation'] + ' verified ' + key[0]
                   + ('' if key[0] == 'director' else ' ' + key[1]) + ' healthy; never replayed')
        current.update(
            state='failed',
            role_reconcile_verified=receipt,
            resolved=dict(by='reconcile', why='later reconcile verified healthy', evidence=proof['operation'],
                          at=c.iso_now().isoformat()),
            verdict=verdict,
        )
        st.record_failure(current, 'reconcile_verified_later', verdict, verdict=verdict)

    try:
        return store.update(op['id'], finish)
    except (OSError, AttributeError, KeyError, TypeError, ValueError, st.StoreError):
        return op


def switch_card_targets(store_or_args, args=None):
    if args is None:
        targets = store_or_args.get('targets') if isinstance(store_or_args, dict) else None
        return list(targets) if isinstance(targets, list) else []
    records = RoleRecords(store_or_args)
    try:
        targets = {}
        for target in args['targets']:
            role, project = identity(target['role'], target.get('project'))
            binding = switch_card_binding(records.get_locked(role, project), action=target.get('action'))
            if binding is None:
                return None
            targets[role + ':' + project] = binding
        return targets
    except (OSError, ValueError, st.StoreError):
        return None


def stale_notice_condition(store, notice: dict, now: float, *, sent: bool = False):
    """Called under Store.lock: only the exact CE role notice's retained condition can end it."""
    source, thread = notice['source'], notice['thread']
    role, project = identity(source['role'], thread['project'])
    if thread != {'project': project, 'task': label(role, project), 'route': 'admin'}:
        return None, None
    if not re.fullmatch(r'role-(route_mismatch|usage_limit|lead_nonclaude):[0-9a-f]{24}', notice['reference']):
        return None, None
    current = RoleRecords(store).get_locked(role, project)
    if not current or current.get('pending'):
        return None, None
    delivery = ' The Telegram delivery receipt is retained.' if sent else ' No send evidence was recorded.'
    if current['state'] == 'retired':
        return 'role', 'The reported role is retired.' + delivery
    if not notice['reference'].startswith('role-route_mismatch:'):
        return None, None
    expected = source.get('requested_route')
    if expected is not None and not _route(expected):
        return None, None
    if expected is None:
        match = re.search(r'fixed route \(([A-Za-z0-9._-]+) ([a-z]+)\)', notice.get('question') or '')
        if not match or notice['question'] != REPORT_TEXT['route_mismatch'].format(
                subject=label(role, project), route=' '.join(match.groups())):
            return None, None
        expected = dict(zip(('model', 'effort'), match.groups()))
    requested = _route(current.get('requested_route'))
    if requested is None:
        return None, None
    if any(requested.get(k) != v for k, v in expected.items()):
        return 'route', 'The notice names a different route from the current requested role route.' + delivery
    observed = current.get('route_observation')
    if (current['state'] in ('running', 'parked') and not current.get('last_code')
            and type(observed) in (int, float) and 0 <= now - observed <= FRESH_SECONDS
            and current.get('effective_route') == requested):
        return 'route', 'A fresh native observation matches the current requested role route.' + delivery
    return None, None


def status_internal(admin, req: dict, who: dict, peer=None) -> dict:
    from om_owner_requests import Refused, Requests
    if req.get('v') != 1:
        raise Refused('Unsupported status request version.')
    role = req.get('role', 'director')
    project = req.get('project')
    view = req.get('view')
    if view in ('mail-peek', 'mail-stop') and (role, project) == ('lead', 'os'):
        from om_lead_mail import role_binding, role_binding_reason
        records = RoleRecords(admin.store)
        binding = role_binding(records)
        if view == 'mail-stop' and binding:
            now = admin.wall()
            binding['recent_cards'] = [row['id'] for row in Requests(admin.store)._rows()
                if row.get('state') == 'open' and row.get('source', {}).get('answer_run') == binding['run']
                and row.get('card', {}).get('status') == 'sent' and 0 <= now - row['created_at'] <= 120]
        reply = {'ok': True, 'binding': binding}
        if binding is None:
            _, reason = role_binding_reason(records)
            if reason:
                reply['reason'] = reason
        return reply
    return lifecycle('status', role, project, admin=admin)


def _front_role(op, args, who, *, admin=None):
    import om_admin
    import om_admin_capabilities as caps
    if admin is None:
        admin = om_admin.Admin()
    cap_id = op['capability']
    cap = caps.get(cap_id)
    action = cap_id.removeprefix('dev.roles.')
    if action == 'park_idle':
        action = 'park'
    if op.get('state') == 'starting':
        def running(row):
            if row['state'] == 'starting':
                row['state'] = 'running'

        op = admin.store.update(op['id'], running)

    def run(target, **kwargs):
        verb = target.get('action', action)
        role, project = target.get('role', 'director'), target.get('project')
        try:
            return lifecycle(verb, role, project, admin=admin, agent=target.get('agent'),
                             model=target.get('model'), effort=target.get('effort'), handoff=target.get('handoff'), **kwargs)
        except RoleProblem as problem:
            return _result(verb, role, project, problem.record, outcome=problem.outcome, code=problem.code,
                           message=problem.message)

    def settle(result):
        outcome = result['outcome']
        state = outcome if outcome in ('succeeded', 'unknown') else 'failed'
        def finish(row):
            settled = state
            if action == 'switch' and row['state'] == 'cancel-requested':
                if state == 'succeeded':
                    settled = 'completed-after-cancel'
                elif state != 'unknown' and any(t['code'] == 'cancelled' for t in result['results']):
                    settled = 'safely-stopped'
            row.update(state=settled, role_result=result)
            if settled in st.REASON_REQUIRED_STATES:
                pair = st._extract_role_failure(result, settled)
                code, message = pair if pair is not None else (
                    ('role_unknown' if settled == 'unknown' else 'role_failed'),
                    f'Role operation {action} settled {settled}.',
                )
                verdict = str(result.get('message') or '').strip() or None
                st.record_failure(row, code, message, verdict=verdict)
            elif result.get('message'):
                row['verdict'] = result['message']

        updated = admin.store.update(op['id'], finish)
        return {'ok': outcome == 'succeeded', 'op': updated, 'role_result': result}

    def check_authority():
        current = admin.store.read(op['id'])
        if current.get('cancel'):
            raise om_admin.Refusal('cancelled', 'The operation was cancelled before the next effect.')
        if any(current.get(key) != op.get(key) for key in (
                'args', 'capability', 'plan_digest', 'epoch', 'initiator', 'switch_card_targets', 'front_claimed')):
            raise om_admin.Refusal('card_changed', f'The admitted {action} operation changed.')
        admin.effect_binding(current, cap, locked=True)

    if action == 'switch':
        from om_hermes_broker import Refusal as BrokerRefusal
        from om_peer import Refusal as PeerRefusal

        targets = switch_card_targets(args)
        expected_targets = op.get('switch_card_targets')

        try:
            with st.admission_lock(admin.store):
                check_authority()
                if ((expected_targets is None and (op.get('initiator') or {}).get('kind') == 'owner-card')
                        or (expected_targets is not None and switch_card_targets(admin.store, args) != expected_targets)):
                    raise om_admin.Refusal('card_changed', 'A target role binding changed after admission. No target ran.')
        except om_admin.Refusal as refused:
            role_result = {
                'outcome': 'held',
                'code': refused.code,
                'results': [_result(t.get('action', 'switch'), t['role'], t.get('project'), None, outcome='held',
                                    code=refused.code, message=str(refused)) for t in targets],
            }
            return settle(dict(role_result, ok=False, message=str(refused)))
        results = []
        for target in sorted(targets, key=lambda target: target['role'] == 'director'):
            role, project = identity(target['role'], target.get('project'))
            verb = target.get('action', action)
            try:
                if role == 'director' and any(row['outcome'] == 'unknown' for row in results):
                    raise om_admin.Refusal('switch_target_unknown', 'The Director stays available while an earlier effect is unresolved.')
                with st.admission_lock(admin.store):
                    check_authority()
                result = run(target, card_check=check_authority, card_target=(expected_targets or {}).get(f'{role}:{project}'),
                             operation_id=op['id'])
            except om_admin.Refusal as refused:
                result = _result(verb, role, project, None, outcome='held', code=refused.code, message=str(refused))
            except (BrokerRefusal, PeerRefusal, KeyError, OSError, subprocess.TimeoutExpired, ValueError, st.StoreError):
                result = _result(verb, role, project, None, outcome='held', code='role_effect_unavailable',
                                 message='The protected role record or native effect was unavailable.')
            results.append(result)
        outcomes = {row['outcome'] for row in results}
        outcome = 'unknown' if 'unknown' in outcomes else 'held' if outcomes == {'held'} else (
            'succeeded' if outcomes == {'succeeded'} else 'failed')
        return settle({'ok': outcome == 'succeeded', 'outcome': outcome, 'results': results})
    if action == 'reconcile':
        return settle(run(args, effect_check=check_authority))
    return settle(run(args))


def _standing_launch_drifted(record, pane, argv, *, proc):
    """Only a positive catalog or scope difference permits /exit. A failed census alone never does."""
    from om_orca_restart import claude_inline_settings, claude_launch_options

    role, route = record['role'], record['effective_route']
    if route['agent'] == 'claude':
        options = claude_launch_options(argv)
        if options is None:
            raise _rebind_hold('route_unverified', 'The provider launch does not match the retained route.')
        if (any(options.get('--' + key) != route[key] for key in ('model', 'effort'))
                or claude_inline_settings(options) != provider_launch_projection(record)['settings']):
            return True
    if role == 'director' and director_catalog_gaps(record, argv):
        return True
    try:
        _rebind_invocation(role, route['agent'], argv, worktree=pane.get('worktreePath'))
        _reopened_provider(pane, role=role, proc=proc)
    except RoleProblem as problem:
        if problem.code == 'rebind_launch_unverified':
            return True
        raise
    return False


def _pending_fence(record):
    pending = record.get('pending')
    return pending if isinstance(pending, dict) and pending.get('kind') == 'fence_in_place' else None


def _attempt_expired(pending, runtime, *, proc):
    """Whether a start attempt belongs to an earlier Orca start or boot and its process is proved gone.

    A reboot ends every process. In the same boot no live process may be the one it named or carry its old terminal."""
    from om_coordinator_launch import _identity

    boot = st.boot_id()
    if (not runtime or pending.get('stage') not in ('exiting', 'launching') or not UUID_RE.fullmatch(str(pending.get('boot_id')))
            or not isinstance(pending.get('runtime'), str) or (pending['runtime'], pending['boot_id']) == (runtime, boot)):
        return False
    if pending['boot_id'] != boot:
        return True
    if pending['stage'] == 'exiting':
        process = pending.get('provider_process')
        if not _identity(process):
            return False
        live = _rebind_live_process(process['pid'], proc=proc)
        return live is None or live['start_ticks'] != process['start_ticks']
    tab, _, leaf = str(pending.get('pane_key') or '').partition(':')
    if not leaf or not pending.get('terminal'):
        return False
    try:
        prove_tab_unused({'handle': pending['terminal'], 'tabId': tab, 'leafId': leaf}, None, proc=proc)
    except RoleProblem:
        return False
    return True


def _fence_pane(adapter, record, runtime, *, pending=None):
    """One exact, unsplit local pane. A stale handle and an unreadable one are different outcomes."""
    rows, _ = recovery_inventory(adapter, runtime)
    own = [p for p in rows if p.get('worktreePath') == record['worktree']]
    if not own:
        if live_terminal(adapter, (pending or record)['terminal'], runtime) is not None:
            raise _rebind_hold('pane_changed', 'The role terminal moved outside its reserved workspace.')
        return None
    if len(own) != 1:
        raise _rebind_hold('ambiguous', 'Multiple terminals occupy the reserved role workspace.')
    pane = own[0]
    if (pane.get('connected') is not True or pane.get('orphaned') is not False
            or any(not pane.get(k) for k in _REBIND_PANE_KEYS if k != 'agentIdentity')
            or pane.get('workerId') or pane.get('taskId') or pane['handle'] == os.environ.get('ORCA_TERMINAL_HANDLE')
            or sum(row.get('tabId') == pane['tabId'] for row in rows) != 1):
        raise _rebind_hold('pane_unverified', 'The reserved role pane is split, inaccessible or in use.')
    key = pane['tabId'] + ':' + pane['leafId']
    if (pending and (pane['handle'], pane['incarnationId'], key, pane['ptyId']) != (
            pending['terminal'], pending['incarnation'], pending['pane_key'], pending.get('pty'))
            or record.get('orca_runtime') == runtime and record['terminal'] == pane['handle']
            and record['incarnation'] != pane['incarnationId']):
        raise _rebind_hold('pane_changed', 'The exact terminal incarnation changed during recovery.')
    meta = {k: pane.get(k) for k in _REBIND_PANE_KEYS}
    _rebind_endpoint(adapter, runtime, meta, record['branch'], pane_key=key)
    seat = RunSeat(pane['handle'], pane['incarnationId'], key, record['worktree'], runtime)
    run_seat_state(adapter, seat, record['run'], former=[record, *_former_terminals(record)],
                   generation=record.get('run_generation'))
    return pane


class _RoleTabs:
    """Which tabs in a seat's worktree are its own, proved not its own, or neither. Orca's rows do not say it.
    `record` names the role, worktree and conversation; `own` adds terminals that receipts prove were the seat's, and
    `other` the pane keys that a receipt proves are another agent's.

    Its own tab has the recorded handle or pane key, or Orca saved the role's conversation for that pane: a record can
    still name the pane from before a model switch. A tab is proved not its own when Orca saved another conversation
    for it, or when no provider runs in it, Orca saved none, and its title is not the role's. Neither: the role is held."""

    def __init__(self, record, own=(), other=()):
        self.record, self.session, self.foreign = record, record.get('provider_session'), frozenset(other)
        self.conversations = self.problem = None
        self.beside = None      # Pane keys proved not the role's in the first list. A tab that opens later is never hidden.
        pending = record.get('pending')
        started = pending.get('pane') if isinstance(pending, dict) else None
        seats = [row for row in (record, pending, started, *_former_terminals(record), *own) if isinstance(row, dict)]
        self.handles = {row.get('terminal') for row in seats}
        self.keys = {row.get('pane_key') for row in seats} - {None}

    @staticmethod
    def key(row):
        return f"{row.get('tabId')}:{row.get('leafId')}"

    def here(self, row):
        """In the seat's worktree. All Analysts share one folder, so their record names the workspace too."""
        return (row.get('worktreePath') == self.record['worktree']
                and self.record.get('workspace_id') in (None, row.get('worktreeId')))

    def saved(self, row):
        import om_orca_status_prune as saved

        if self.conversations is None and self.problem is None:
            try:
                self.conversations = saved.owner_saved_panes()['conversations']
            except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
                self.problem = type(error).__name__
        return (self.conversations or {}).get(self.key(row))

    def own(self, row):
        return (row.get('handle') in self.handles or self.key(row) in self.keys
                or bool(self.session) and self.saved(row) == self.session)

    def _is_seat_title(self, title) -> bool:
        from om_orca_names import _TAB_PREFIX

        role = self.record.get('role')
        prefix = _TAB_PREFIX.get(role)
        if not prefix:
            return True
        text = str(title or '').strip()
        if role == 'coordinator':
            return text == prefix or text.startswith(prefix + ' │ ')
        return text.startswith(prefix + ' │ ')

    def others(self, rows):
        """The rows in this worktree that are proved not the role's. A pane that shares the role's tab never is."""
        here = [row for row in rows if isinstance(row, dict) and self.here(row)]
        own = {id(row) for row in here if self.own(row)}
        tabs = {row.get('tabId') for row in here if id(row) in own}
        if self.beside is not None:
            return [row for row in here if self.key(row) in self.beside and row.get('tabId') not in tabs]
        found = [row for row in here if id(row) not in own and row.get('tabId') not in tabs and self.problem is None and (
            self.saved(row) or self.key(row) in self.foreign or row.get('agentIdentity') in (None, '', 'shell')
            and not self._is_seat_title(row.get('title')))]
        self.beside = {self.key(row) for row in found}
        return found

    def require_known(self, rows):
        """Hold before any close or start while a tab here may be the role's and is not proved to be."""
        others = {id(row) for row in self.others(rows)}
        for row in rows:
            if not self.here(row) or id(row) in others or self.own(row):
                continue
            if self.problem:
                raise RoleProblem('waiting', 'tab_saved_panes_unverified',
                                  f'The saved panes could not be read ({self.problem}), so no tab is closed.')
            raise RoleProblem('held', 'role_tab_unproved', f"{row['handle']} in {self.record['worktree']} may be this "
                              "seat's tab, but that is not proved. It stays open and nothing is started beside it.")

    def view(self, adapter):
        """The same Orca adapter without the tabs proved not the role's: they are never closed, nor used to start in."""
        checked, orca = copy.copy(adapter), adapter.orca

        def prune(node, tabs):
            if isinstance(node, dict) and isinstance(node.get('tabs'), list):
                return dict(node, tabs=[tab for tab in node['tabs']
                                        if not (isinstance(tab, dict) and tab.get('tabId') in tabs)])
            if isinstance(node, dict):
                return {key: prune(value, tabs) if key in ('root', 'first', 'second') else value
                        for key, value in node.items()}
            return node

        def call(*words, **options):
            reply = orca(*words, **options)
            result = reply.get('result') if isinstance(reply, dict) and reply.get('ok') is True else None
            if words[:2] == ('terminal', 'list') and isinstance(result, dict) and isinstance(result.get('terminals'), list):
                gone = self.others(result['terminals'])
                if gone:
                    tabs, rows = {row.get('tabId') for row in gone}, result['terminals']
                    result = dict(result, terminals=[row for row in rows if not any(row is other for other in gone)])
                    if type(result.get('totalCount')) is int:
                        result['totalCount'] -= len(gone)
                    if isinstance(result.get('visualLayouts'), list):
                        result['visualLayouts'] = [prune(layout, tabs) for layout in result['visualLayouts']]
                    return dict(reply, result=result)
            if words[:2] == ('agent', 'list') and isinstance(result, dict) and isinstance(result.get('agents'), list):
                kept = [row for row in result['agents']
                        if not (isinstance(row, dict) and row.get('paneKey') in (self.beside or ()))]
                gone = len(result['agents']) - len(kept)

                def less(counts):
                    return {key: value - gone if key in ('total', 'totalCount') and type(value) is int else value
                            for key, value in counts.items()}
                result = dict(less(result), agents=kept)
                if isinstance(result.get('page'), dict):
                    result['page'] = less(result['page'])
                return dict(reply, result=result)
            return reply

        checked.orca = call
        return checked


def _finish_role_fence(records, adapter, record, runtime, *, effect_check, proc, deadline=None):
    pending = record['pending']
    pane = _fence_pane(adapter, record, runtime, pending=pending)
    if not pane or pane.get('agentIdentity') != record['effective_route']['agent']:
        _wait_seat_ready(adapter, pending['terminal'], deadline=deadline)
        pane = _fence_pane(adapter, record, runtime, pending=pending)
    if not pane or pane.get('agentIdentity') != record['effective_route']['agent']:
        raise RoleProblem('waiting', 'fence_relaunch_unverified', 'Waiting for the fenced provider to start.')
    draft = dict(record, pending=None, terminal=pending['terminal'], incarnation=pending['incarnation'],
                 boot_id=pending['boot_id'], orca_runtime=runtime, status_nonce=pending['status_nonce'],
                 pane_key=pending['pane_key'], provider_process=None,
                 session_reuse=dict(mode='resumed', session=record['provider_session']))
    observed = _reconcile_process_observation(draft, proc=proc)
    if (not observed or observed.get('handle') != draft['terminal'] or observed.get('pane_key') != draft['pane_key']
            or draft['role'] == 'director' and director_catalog_gaps(draft, observed.get('argv'))):
        raise RoleProblem('waiting', 'fence_relaunch_unverified', 'The new provider has not proved its exact role pane.')

    def publish_check():
        effect_check()
        fresh = _fence_pane(adapter, record, runtime, pending=pending)
        if (st.boot_id() != pending['boot_id'] or not fresh
                or fresh.get('agentIdentity') != record['effective_route']['agent']):
            raise _rebind_hold('pane_changed', 'The attempt lost its exact pane before publication.')

    result = _reconcile_fenced_role(records, adapter, draft, effect_check=publish_check, proc=proc,
                                     observed=observed, attempt_record=record, expected_runtime=runtime)
    if not result.get('ok'):
        raise RoleProblem(result.get('outcome') or 'held', result['code'], result['message'])
    return dict(result, code='fenced_in_place')


ROLE_EXIT_TRIES = 10    # Passes that wait for a sent /exit; the first tries of the service are as many.


class NeedsPerson(RoleProblem):
    """A hold that no later pass ends by itself, only the command that a person runs by hand."""

    def __init__(self, code, message):
        super().__init__('held', code, message + ' By hand: sudo omctl host orca resume-owed apply')


def _may_exit(record, start, by_hand):
    """Refuse a second /exit of this role in one Orca start (its InvocationID). A person's command is no second one.

    The first one is saved in `exit_start` before it is sent. An unreadable mark or an unknown start allows none."""
    from om_orca_restart import INVOCATION

    mark = record.get('exit_start')
    known = [value is None or isinstance(value, str) and INVOCATION.fullmatch(value) for value in (mark, start)]
    if not by_hand and (start is None or not all(known) or mark == start):
        raise NeedsPerson('rebind_launch_unverified', 'The role runs without its launch settings, and in this Orca '
                          'start OS may not end it once more.')


def fence_in_place_standing_role(records, adapter, record, *, effect_check, expected_runtime=None,
                                 proc=pathlib.Path('/proc'), start=None, by_hand=False, deadline=None):
    """Fence a running role. A later sweep observes any interrupted exit or launch before another effect.

    It is ended for that at most once per Orca `start`, unless a person asks (`by_hand`)."""
    from om_orca_restart import MAX_ARGV
    from om_coordinator_launch import _identity
    from om_orca_resume import check_no_restored_role_session

    role, project = identity(record['role'], record.get('project'))
    place = placement(role, project)
    if problem := _director_branch_problem(role, place, record):
        raise RoleProblem('held', *problem)
    pending = _pending_fence(record)
    if (not effect_check or record['state'] != 'running' or not settled_standing_role(dict(record, pending=None))
            or record.get('pending') is not None and not pending):
        raise _rebind_hold('record_unverified', 'The running role has no settled launch binding.')
    route, boot = admitted_route(record), st.boot_id()
    session = _bring_back_session(record, place, route, allow_running_shell=True)
    rows, runtime = recovery_inventory(adapter, expected_runtime)
    former = {row.get('terminal') for row in _former_terminals(record)} - {pending['terminal'] if pending else None}
    for row in rows:
        if (row['handle'] in former and row.get('connected') is not False
                and row.get('agentIdentity') not in (None, '', 'shell')):
            raise RoleProblem('held', 'role_former_tab_live', f"An agent still runs in {row['handle']}, a tab this role "
                              'had before. Nothing is closed or started beside it.')
    if pending and (pending.get('runtime') != runtime or pending.get('boot_id') != boot
                    or pending.get('stage') not in ('exiting', 'launching')
                    or not all(pending.get(k) for k in ('terminal', 'incarnation', 'pane_key', 'attempt', 'pty'))
                    or not NONCE_RE.fullmatch(str(pending.get('status_nonce')))):
        raise _rebind_hold('attempt_changed', 'The previous recovery attempt has no matching runtime and boot.')
    attempt = _RoleLaunch(records, role, project, record, effect_check)
    checked = writes_checked(adapter, effect_check)

    def finish():
        return _finish_role_fence(records, adapter, attempt.saved, runtime, effect_check=effect_check, proc=proc,
                                  deadline=deadline)

    def absent(shell=None):
        prior = record if boot == record['boot_id'] else dict(record, boot_id=boot, provider_process=None)
        if pending and pending['terminal'] != prior['terminal']:
            if not _prove_session_absent(dict(prior, terminal=pending['terminal'], incarnation=pending['incarnation']),
                                         proc=proc, shell=shell):
                raise RoleProblem('waiting', 'role_session_live_elsewhere', 'The restored role pane is still in use.')
        if not _prove_session_absent(prior, proc=proc, shell=shell):
            raise RoleProblem('waiting', 'role_session_live_elsewhere', 'The retained role session is not proved absent.')

    def remember(pane, stage, **fields):
        nonlocal pending
        pending = dict(kind='fence_in_place', stage=stage, attempt=secrets.token_hex(12), boot_id=boot,
                       runtime=runtime, terminal=pane['handle'], incarnation=pane['incarnationId'], pty=pane['ptyId'],
                       pane_key=pane['tabId'] + ':' + pane['leafId'], status_nonce=record.get('status_nonce') or uuid.uuid4().hex,
                       **fields)
        attempt.change(lambda row: row.update(pending=pending, **(
            {'exit_start': start or None, 'exit_tries': 0} if stage == 'exiting' else {})), locked=True)

    def exited(*, again=False):
        process = pending.get('provider_process')
        if not _identity(process):
            raise _rebind_hold('attempt_changed', 'The exit attempt lacks an exact provider identity.')
        live = _rebind_live_process(process['pid'], proc=proc)
        if not live or live['start_ticks'] != process['start_ticks']:
            return
        if again:   # A later pass. Whether /exit was sent, or lost when the pass was killed, is not recorded.
            tries = attempt.saved.get('exit_tries')
            tries = tries if type(tries) is int else 0
            if tries >= ROLE_EXIT_TRIES:
                raise NeedsPerson('unfenced_exit_pending', 'The role got /exit and still runs.')
            with attempt.guard():
                attempt.change(lambda row: row.update(exit_tries=tries + 1), locked=True)
        raise RoleProblem('waiting', 'unfenced_exit_pending', 'Waiting for the provider to finish /exit.')

    def close_dead(rows, *, woken_out=None):
        _RoleTabs(dict(record, pending=pending)).require_known(rows)
        for row in rows:
            if row.get('worktreePath') != place['worktree'] or row.get('connected') is not False:
                continue
            with attempt.guard():
                if pending and row['handle'] != pending['terminal']:
                    raise _rebind_hold('pane_changed', 'An unrelated terminal appeared during recovery.')
                close_dead_tab(adapter, row, runtime, session=session, effect_check=effect_check, proc=proc,
                               allow_woken=True, woken_out=woken_out)

    if pending and pending['stage'] == 'launching':
        if any(row.get('worktreePath') == place['worktree'] for row in rows):
            return finish()
        # Only a confirmed missing terminal and a clean process census settle a vanished launch.
        if live_terminal(adapter, pending['terminal'], runtime) is not None:
            raise _rebind_hold('attempt_changed', 'The previous launch is still present.')
        absent()
    elif pending:
        try:
            exited(again=True)
        except NeedsPerson:
            if not by_hand:
                raise
            pending = None      # Ask it once more, after every check below.
    check_no_restored_role_session(adapter, place['worktree'], readable=True)       # Before any close, /exit or start.
    woken_panes = []
    close_dead(rows, woken_out=woken_panes)
    pane = _fence_pane(adapter, record, runtime, pending=pending)
    if woken_panes:
        woken_expected = woken_panes[-1]
        if (not pane or any(pane.get(k) != woken_expected.get(k)
                            for k in ('handle', 'incarnationId', 'ptyId', 'tabId', 'leafId',
                                      'worktreeId', 'worktreePath'))):
            raise _rebind_hold('pane_changed', 'The woken role pane changed before fencing.')
    if pane and not pending and pane.get('agentIdentity') not in (None, '', 'shell'):
        if pane['agentIdentity'] != route['agent']:
            raise _rebind_hold('route_mismatch', 'The restored provider is not this role.')
        with attempt.guard():
            process, argv = _reopened_provider(pane, role=role, allow_unfenced=True, proc=proc)
            require_exit_session(adapter, runtime, pane, argv, process, record, route)
            if not _standing_launch_drifted(record, pane, argv, proc=proc):
                raise _rebind_hold('fence_present', 'The current provider already has its launch fence.')
            _may_exit(record, start, by_hand)
            if not _pane_turn_idle(adapter, pane):
                raise RoleProblem('waiting', 'seat_mid_turn', 'The role is working. Recovery will retry when idle.')
            fresh = _fence_pane(adapter, record, runtime)
            if (not fresh or any(fresh.get(k) != pane.get(k) for k in _REBIND_PANE_KEYS)
                    or _reopened_provider(fresh, role=role, allow_unfenced=True, proc=proc) != (process, argv)):
                raise _rebind_hold('pane_changed', 'The provider changed before /exit.')
            require_exit_session(adapter, runtime, fresh, argv, process, record, route)
            require_empty_composer(adapter, fresh, runtime)
            remember(fresh, 'exiting', provider_process=process)
            _local_role_call(checked, 'terminal', 'send', '--terminal', pane['handle'], '--text', '/exit', '--enter',
                             write=True)
        exited()
        close_dead(recovery_inventory(adapter, runtime)[0])
        pane = _fence_pane(adapter, record, runtime, pending=pending)

    if pane:
        with attempt.guard():
            fresh = _fence_pane(adapter, record, runtime, pending=pending)
            if not fresh or any(fresh.get(k) != pane.get(k) for k in _REBIND_PANE_KEYS):
                raise _rebind_hold('pane_changed', 'The surviving shell changed.')
            row = require_idle_shell(adapter, fresh, runtime, proc=proc)
            path = proc / str(row['pid'])
            if row['session'] != row['pid'] or not _is_trusted_shell(
                    path, _read_bounded_nul_words(path / 'cmdline', MAX_ARGV)):
                raise _rebind_hold('shell_unverified', 'The surviving process is not the interactive login shell.')
            shell = {key: row[key] for key in ('pid', 'start_ticks')}
            absent(shell)
            if require_idle_shell(adapter, fresh, runtime, proc=proc) != row:
                raise _rebind_hold('shell_unverified', 'The login shell changed during recovery.')
            remember(fresh, 'launching', create_sent=time.time())
            draft = _role_launch_record('bring-back', record, place, route, session, pending['status_nonce'])
            command = 'exec ' + _role_launch_command(draft, remove_env=('OM_OWNER_SESSION',), prepare=True)
            _local_role_call(checked, 'terminal', 'send', '--terminal', pane['handle'], '--text', command, '--enter',
                             write=True, launch=draft)
        return finish()

    # The tab disappeared. Settle the old attempt only on positive absence and use guarded bring-back.
    def before_create():
        absent()
        check_no_restored_role_session(adapter, place['worktree'])
        if _fence_pane(adapter, record, runtime, pending=pending) is not None:
            raise _rebind_hold('pane_changed', 'A role pane opened before replacement.')

    before_create()
    if pending:
        with attempt.guard():
            attempt.change(lambda row: row.update(pending=None), locked=True)
    saved = _launch_role('bring-back', role, project, records, checked, attempt.saved, place, route,
                         retained_session=session, cross_runtime=runtime, card_check=effect_check,
                         before_create=before_create, vanished_running=record['boot_id'] == boot, recovery=True,
                         deadline=deadline)
    return dict(ok=True, code='fenced_session_resumed', native_state='live', record=saved,
                **standing_role_readback(adapter, saved, proc=proc))


def begun_recovery(row) -> bool:
    """Whether this role is `starting` because the recovery itself created its tab and has not finished proving it."""
    pending = row.get('pending')
    return (row.get('state') == 'starting' and isinstance(pending, dict) and pending.get('kind') == 'role_launch'
            and pending.get('action') == 'bring-back' and pending.get('recovery') is True)


#: Holds of a role that end by themselves: a busy seat, a tab Orca is still starting, an old process still ending.
#: A read without an answer is not named here: `answers_noted` sees it, whatever the hold is called.
_ROLE_WAITS = frozenset((
    'seat_mid_turn', 'unsent_composer_text', 'composer_state_unverified', 'shell_not_idle', 'terminal_list_incomplete',
    'rebind_inventory_unavailable', 'rebind_topology_unverified', 'rebind_launch_unverified', 'rebind_attempt_changed'))
#: What a tab the recovery just created cannot prove yet: its agent needs seconds to start and to report its session.
_ROLE_START_WAITS = frozenset((
    'rebind_no_candidate', 'rebind_pane_unverified', 'role_pane_unverified', 'rebind_process_unverified',
    'rebind_session_unavailable', 'rebind_route_unavailable', 'rebind_launch_unverified', 'role_effect_unavailable'))
ROLE_START_SECONDS = 900    # As long as the service itself tries.


def _role_waits(records, role, project, outcome, code, *, run_use_sent=False) -> bool:
    """Whether a later pass may bring this held role back. `run_use_sent`: an earlier pass already sent its Run use."""
    if code == 'run_use_unverified':
        return not run_use_sent     # Sent just now, end unknown: the next pass first reads who holds the Run.
    row = records.get(role, project) or {}
    if code in _ROLE_START_WAITS and (begun_recovery(row) or _just_typed(row)):
        sent = row['pending'].get('create_sent')
        return type(sent) is float and 0 <= time.time() - sent < ROLE_START_SECONDS
    return outcome == 'waiting' or code in _ROLE_WAITS


def _just_typed(row) -> bool:
    """Whether the recovery typed this role's start into its own tab and has not proved it yet."""
    pending = _pending_fence(row) or {}
    return pending.get('stage') == 'launching' and type(pending.get('create_sent')) is float


def recover_standing_roles(store, adapter, *, proc=pathlib.Path('/proc'), effect_check=None, fence_in_place=False,
                           only=None, expected_runtime=None, start=None, by_hand=False, bind_unproved=False,
                           deadline=None) -> dict:
    """Adopt restored roles and, when authorized, recover unfenced panes through their normal exit.

    An adopted role is BACK only when its readback proves the launch and the retained Run. With an `effect_check`, the
    authority this pass writes under, a role that is back in its pane also gets its retained Run back, unless an
    earlier pass saw Orca take that without effect (`bind_unproved`). Roles parked or retired on purpose are never
    touched, even when a pane occupies their worktree. `start` and `by_hand`: see fence_in_place_standing_role."""
    from om_admin import Refusal

    records, native = RoleRecords(store), adapter
    scan = records.inspect_rows(include_unstarted=False)

    def recover(row, role, project):
        seat_label = label(role, project) if role in ('director', 'lead') else f'{role}/{project}'
        fallback = ('sudo omctl tasks roles director reconcile apply --json' if role == 'director'
                    else f'sudo omctl tasks roles lead {project} reconcile apply --json')
        try:
            place = placement(role, project)
        except (RecordError, ValueError) as exc:
            return {'role': role, 'project': project, 'label': seat_label, 'status': 'held',
                    'code': 'placement_invalid', 'message': str(exc), 'fallback': fallback}
        if row.get('state') in ('parked', 'retired', 'reserved', 'unstarted'):
            return {'role': role, 'project': project, 'label': seat_label, 'status': 'skipped',
                    'code': row['state'], 'message': f"Role is {row['state']}."}
        if problem := _director_branch_problem(role, place, row):
            return {'role': role, 'project': project, 'label': seat_label, 'status': 'held',
                    'code': problem[0], 'message': problem[1], 'fallback': fallback}

        pending, runtime, expired = _pending_fence(row), expected_runtime, False
        if pending and fence_in_place and effect_check:
            try:
                runtime = recovery_inventory(native)[1]  # What the caller knows may be the runtime of the attempt itself.
            except RoleProblem as exc:
                return {'role': role, 'project': project, 'label': seat_label, 'status': 'held', 'code': exc.code,
                        'message': str(exc), 'fallback': fallback, 'waiting': True}
            expired = _attempt_expired(pending, runtime, proc=proc)
        if expired:
            attempt = _RoleLaunch(records, role, row.get('project'), row, effect_check)
            try:
                with attempt.guard():
                    attempt.change(lambda current: current.update(pending=None), locked=True)
            except RoleProblem as exc:
                if exc.refused:
                    raise Refusal(exc.code, exc.message) from exc
                return {'role': role, 'project': project, 'label': seat_label, 'status': 'held', 'code': exc.code,
                        'message': str(exc), 'fallback': fallback, 'waiting': True}
            row, pending = attempt.saved, None
        adapter = _RoleTabs(dict(row, worktree=place['worktree'])).view(native)
        if fence_in_place and effect_check and begun_recovery(row):
            # The tab is there: finish the proofs of that start. This creates no tab and never sends a second Run use.
            res = _reconcile_bring_back(records, adapter, row, place, allow_run_use=True, effect_check=effect_check)
            if not res.get('ok'):
                return {'role': role, 'project': project, 'label': seat_label, 'status': 'held', 'code': res['code'],
                        'message': res.get('message') or '', 'fallback': fallback, 'waiting': _role_waits(
                            records, role, row.get('project'), res.get('outcome'), res['code'],
                            run_use_sent=row['pending'].get('run_use') is True)}
        else:
            res = (dict(code='role_pending') if pending else _reconcile_reopened(
                records, adapter, row, place, proc=proc, effect_check=effect_check, expected_runtime=runtime,
                repair_process=False, boot_only=fence_in_place and row.get('boot_id') != st.boot_id()))
        if isinstance(res.get('fenced'), str):
            raise Refusal(res['fenced'], res.get('message') or 'Standing role recovery lost its authority.')
        gap = (res.get('unproved') or {}).get('code') or res.get('code')
        if fence_in_place and effect_check and (pending or gap in (
                'rebind_launch_unverified', 'rebind_process_unverified', 'director_catalog_unverified',
                'role_provider_unfenced', 'rebind_no_candidate', 'rebind_pane_unverified')):
            try:
                res = fence_in_place_standing_role(records, adapter, res.get('record') or row,
                                                    effect_check=effect_check, expected_runtime=runtime, proc=proc,
                                                    start=start, by_hand=by_hand, deadline=deadline)
            except (RoleProblem, OSError, ValueError, st.StoreError) as exc:
                if isinstance(exc, RoleProblem) and exc.refused:
                    raise Refusal(exc.code, exc.message) from exc
                code = getattr(exc, 'code', 'fence_readback_unverified')
                waiting = not isinstance(exc, NeedsPerson) and _role_waits(
                    records, role, row.get('project'), getattr(exc, 'outcome', None), code)
                typed = waiting and _just_typed(records.get(role, row.get('project')) or {})
                return dict(role=role, project=project, label=seat_label, status='held', code=code,
                            message=('It was started, its proof follows. ' if typed else '') + str(exc),
                            fallback=fallback, waiting=waiting)
        res = _refresh_lead_sidebar(adapter, res, effect_check=effect_check)
        if res.get('ok') and res.get('code') in ('reconciled_live', 'reconciled_rebound', 'fenced_in_place',
                                                  'fenced_session_resumed'):
            rec = res.get('record') or {}
            if bind_unproved and res.get('unproved'):
                res = dict(res, bind_unproved=True)
            prior_gen = rec.get('run_generation')
            item = proved_role_item(
                adapter, {'role': role, 'project': project, 'label': seat_label, 'status': 'back',
                 'code': res['code'], 'handle': rec.get('terminal'), 'run_generation': rec.get('run_generation'),
                 **({'sidebar_parent': res['sidebar_parent']} if 'sidebar_parent' in res else {})}, res, rec,
                fallback=fallback, proc=proc, records=records, effect_check=effect_check)
            if effect_check and item['status'] == 'back' and rec.get('run'):
                returned = res['code'] != 'reconciled_live' or item.get('run_generation') != prior_gen
                left = wake_waiting_mail(writes_checked(native, effect_check), rec['run'], rec.get('terminal'),
                                         rec.get('orca_runtime'), always=returned,
                                         process=rec.get('provider_process'), proc=proc)
                if left:
                    item['message'] = ' '.join(filter(None, (item.get('message'), left)))
            return item
        code = res.get('code') or 'reconcile_held'
        msg = res.get('message') or ''
        if code in ('rebind_pane_unverified', 'rebind_process_unverified'):
            try:
                wt_panes = [p for p in _rebind_inventory(adapter)[0].values()
                            if p['connected'] and p['worktreePath'] == place['worktree']]
            except RoleProblem:
                wt_panes = []
            if len(wt_panes) == 1 and not wt_panes[0].get('agentIdentity'):
                code = 'relaunch_required'
                msg = 'Restored pane is at an idle shell; relaunch fenced without raw PTY injection.'
                fallback = (
                    'director_launch=$(sudo omctl tasks roles director relaunch-in-pane apply) && eval "$director_launch"'
                    if role == 'director'
                    else f'Close the idle shell tab, then run: sudo omctl tasks roles lead {project} bring-back apply --json'
                )
        return {'role': role, 'project': project, 'label': seat_label, 'status': 'held',
                'code': code, 'message': msg, 'fallback': fallback}

    items = []
    rows_sorted = sorted(scan['rows'], key=lambda r: (0 if r['role'] == 'director' else 1, str(r.get('project') or '')))
    for row in rows_sorted:
        role, project = row['role'], row.get('project') or 'os'
        if only and (role, project) != only:
            continue
        try:
            item = recover(row, role, project)
        except Refusal as refused:
            seat_label = label(role, project) if role in ('director', 'lead') else f'{role}/{project}'
            fallback = ('sudo omctl tasks roles director reconcile apply --json' if role == 'director'
                        else f'sudo omctl tasks roles lead {project} reconcile apply --json')
            items.append({'role': role, 'project': project, 'label': seat_label, 'status': 'held',
                          'code': refused.code, 'message': str(refused), 'fallback': fallback,
                          'fenced': refused.code})
            return dict(ok=False, items=items, errors=scan['errors'], fenced=refused.code)
        items.append(item)
        if isinstance(item.get('fenced'), str):
            return dict(ok=False, items=items, errors=scan['errors'], fenced=item['fenced'])
    ok = scan['ok'] and all(item['status'] in ('back', 'skipped') for item in items)
    return {'ok': ok, 'items': items, 'errors': scan['errors']}


STEPS = {}
PLANNERS = {
    'dev.roles.switch': lambda args, ctx: {'targets': list(args.get('targets') or ())},
}
NETWORK = {}
LAUNCH = {}
READBACK = {}
FRONT = {
    'dev.roles.' + verb: _front_role
    for verb in ('start', 'status', 'park', 'resume', 'reconcile', 'retire', 'reestablish', 'park_idle', 'switch')
}


# ---------- CLI entry point (`omctl tasks roles ...`) ----------

def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    ap = argparse.ArgumentParser(prog='omctl tasks roles')
    ap.add_argument('role', choices=('director', 'lead'))
    ap.add_argument('rest', nargs='+')
    ap.add_argument('--json', action='store_true')
    ap.add_argument('--model')
    ap.add_argument('--effort')
    ap.add_argument('--agent')
    ap.add_argument('--handoff')
    ap.add_argument('--client-ref')
    argv, applied = c.take_apply(argv)
    args = ap.parse_args(argv)
    if args.role == 'lead':
        if len(args.rest) < 2:
            ap.error('lead requires PROJECT ACTION')
        project, action = args.rest[0], args.rest[1]
    else:
        project, action = 'os', args.rest[0]
    if action in ('start', 'resume', 'reestablish', 'switch') and _refuses_lead_agent(args.role, args.agent):
        if args.json:
            print(json.dumps({'ok': False, 'code': 'lead_agent', 'message': LEAD_AGENT_REFUSAL}))
        else:
            print(LEAD_AGENT_REFUSAL, file=sys.stderr)
        return 1
    if action == 'adopt-this-tab':
        if (applied or len(args.rest) != (2 if args.role == 'lead' else 1) or args.json
                or any(value is not None for value in (args.model, args.effort, args.agent, args.handoff,
                                                        args.client_ref))):
            ap.error('Run adopt-this-tab with sudo inside the role tab, without other options.')
        try:
            _adopt_this_tab(RoleRecords(st.Store()), Native(project), args.role, project)
        except (RoleProblem, RecordError, OSError, ValueError, st.StoreError) as error:
            message = error.message if isinstance(error, RoleProblem) else str(error)
            print(f'Role adoption held. {message}', file=sys.stderr)
            return 1
        return 0
    if action == 'relaunch-in-pane':
        if (args.role != 'director' or not applied or len(args.rest) != 1 or args.json
                or any(value is not None for value in (args.model, args.effort, args.agent, args.handoff,
                                                        args.client_ref))):
            ap.error('Use the Director shell command substitution with apply and no other options.')
        try:
            print(_director_relaunch_command(RoleRecords(st.Store()), Native(project)))
        except (RoleProblem, RecordError) as error:
            message = error.message if isinstance(error, RoleProblem) else str(error)
            print('Director relaunch held. ' + message, file=sys.stderr)
            if isinstance(error, RoleProblem) and error.detail is not None:
                print(error.detail, file=sys.stderr)
            return 1
        print('After Claude opens, run this inside the relaunched Director pane.\n'
              '  sudo omctl tasks roles director reconcile apply --json', file=sys.stderr)
        return 0
    if action != 'status' and not applied:
        plan = {'ok': True, 'plan': True, 'role': args.role, 'project': project, 'action': action,
                'agent': args.agent, 'model': args.model, 'effort': args.effort}
        if action == 'reconcile':
            plan.update(reconcile_preview(args.role, project))
        print(json.dumps(plan, ensure_ascii=False) if args.json else f'PLAN: {args.role}/{project} {action} (pass apply)')
        if action == 'reconcile' and not args.json:
            for row in plan['changes'] or ():
                print(f"  {row['field']}: {row['old']} -> {row['new']}")
            if not plan['changes'] and not plan.get('sidebar_parent') and not plan.get('sidebar_parent_unread'):
                print('  ' + (plan.get('changes_unread') or 'No field would change.'))
            if plan.get('sidebar_parent'):
                move = plan['sidebar_parent']
                print(f"  Sidebar parent: move {move['lead']} under {move['parent']}.")
            elif plan.get('sidebar_parent_unread'):
                print(f"  Sidebar parent: could not be read: {plan['sidebar_parent_unread']}")
            if plan.get('run_returned'):
                print('  The Run is not held by this tab. Apply also tries to give it back.')
        return 0
    try:
        result = lifecycle(action, args.role, project, agent=args.agent, model=args.model,
                           effort=args.effort, handoff=args.handoff, rebind=action == 'reconcile',
                           reassociate=action == 'reconcile',
                           director_relaunch=action == 'reconcile' and args.role == 'director' and os.geteuid() == 0)
    except RoleProblem as problem:
        if problem.record is None:
            raise
        result = _result(action, args.role, project, problem.record, outcome=problem.outcome, code=problem.code,
                         message=problem.message)
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        message = ' ' + result['message'] if result['message'] else ''
        print(f"{result['role']}/{result['project']}: {result['code']} ({result['native_state']}){message}")
        if result.get('sidebar_parent'):
            print('Sidebar parent ' + result['sidebar_parent'] + '.')
    return 0 if result['ok'] else 1
