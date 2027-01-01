"""CE coordinator and Analyst launcher with launch-layer MCP & browser-scope enforcement (R5/R7).

Standard library + lean CE imports. Dead `run --` subreaper and `--adopt-analyst`
machinery removed in B4; preserves `start`, `profile_launch_argv`,
`OM_BROWSER_SCOPE`/`OM_BROWSER_ROLE` enforcement, Analyst display-record tracking,
and pinned `codex_runtime_paths`.
"""
from __future__ import annotations

import contextlib
import copy
import dataclasses
import fcntl
import functools
import hashlib
import json
import math
import os
import pathlib
import re
import secrets
import shlex
import socket
import sqlite3
import stat
import struct
import subprocess
import sys
import time
import types
import uuid

from om_roles_thin import (
    COORDINATOR_COMPLEX_LABEL, DIRECTOR_BRANCH, ROLE_BROWSER_POLICY, ROLE_DENIED_MCP_SERVERS,
    STATUS_FILE_MAX_BYTES, STATUSLINE_INTERVALS, role_browser_env, role_mcp_flags,
)

PROC = pathlib.Path('/proc')
FOLDER = pathlib.Path('/var/lib/om/admin/coordinator')
COMMAND = ('/usr/bin/python3', '-I', '/usr/local/lib/om/bin/om-coordinator-launch', 'run', '--')
HANDLE = re.compile(r'term_[A-Za-z0-9-]{1,96}\Z')
OP = re.compile(r'op-[0-9a-f]{12}\Z')
UUID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z')
HELD, USAGE = 75, 2
FOOTER = ['model-with-reasoning', 'session-id', 'five-hour-limit', 'weekly-limit']
CLAUDE_REMOVE_ENV = ('CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION',)
STATUS_BOOT = ("import sys; sys.path.insert(0, '/usr/local/lib/om/lib'); "
               "import om_roles_thin; raise SystemExit(om_roles_thin.statusline_main(sys.argv[1:]))")
ANALYST_LABEL = 'Analyst · '
CODEX_NO_MCP_FLAGS = tuple(role_mcp_flags('coordinator', 'codex'))
CLAUDE_NO_MCP_FLAGS = tuple(role_mcp_flags('coordinator', 'claude'))
BROWSER_SCOPES = ('none', 'readonly', 'full')
ANALYST_SCOPES = ('single-repo', 'cross-repo', 'host-wide')
DEFAULT_ANALYST_SCOPE = 'single-repo'
ANALYSTS_ROOT_REL = ('.local', 'share', 'ce-dev-analysts')
ANALYSTS_ROOT_MODE = 0o700
ANALYSTS_ROOT_WORKSPACE_NAME = 'Lab'
ANALYSTS_STATUS_PROJECT = 'ce-dev-analysts'
ANALYST_DISPLAY_SEP = ' · '
ANALYST_LAUNCH_READY_SECONDS = 30
_ANALYST_LAUNCH_WAKE_ENV = 'OM_ANALYST_LAUNCH_WAKE'
_ANALYST_LAUNCH_WAKE_PREFIX = '\0om-analyst-launch-'
INSTANCE_UUID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z', re.I)
FOLDER_SELECTOR_PREFIXES = ('id:', 'folder:', 'identity:')
DESIGNER_PROFILE = 'ui-design'
DESIGNER_PROFILE_ROLE = 'implement'
DESIGNER_ASTRA_ROUTE = 'codex/gpt-6.3-astra/high'
DESIGNER_REASON_MAX_CHARS = 200
# Match Pod's profile key syntax when reading persisted launch records.
PROFILE_NAME = re.compile(r'[a-z][a-z0-9_-]*')
DESIGNER_CLI_USAGE = (
    'om-coordinator-launch designer --title TITLE (--spec TEXT | --spec-file PATH) '
    '[--profile NAME] [--route AGENT/MODEL/EFFORT --reason TEXT] [--name NAME] [--objective ID] '
    '[--startup-shell HANDLE]'
)
RESUME_CLI_USAGE = (
    'om-coordinator-launch resume --worktree WT [--objective ID] '
    '[--route AGENT/MODEL/EFFORT [--whole-seat] (--owner-card oq-... | --words TEXT)] '
    '[--refused-reason TEXT] [--refused-agent AGENT] [--wait-ms MS] [--no-prompt]'
)
COORDINATOR_OWNER_WORDS_MAX = 500
_COORDINATOR_ROUTE_SWITCH_KEYS = frozenset({
    'reason', 'in_chain', 'reserved_tier', 'lead_run', 'owner_card', 'owner_words',
})
_COORDINATOR_ROUTE_SWITCH_REASONS = frozenset({'lead_route_switch'})
_OWNER_CARD_REJECT_ANSWERS = frozenset({
    'no', 'reject', 'rejected', 'decline', 'declined', 'deny', 'denied',
    'cancel', 'cancelled', 'canceled', 'not now', 'not approved', 'unapproved',
    'disapproved', 'never', 'keep', 'stop', 'hold off', 'park', 'skip',
})
_OWNER_REFUSAL_RE = re.compile(
    r"(?:\b(?:no|nope|nah|never|not|don['\u2019]?t|doesn['\u2019]?t|didn['\u2019]?t|"
    r"won['\u2019]?t|wouldn['\u2019]?t|can['\u2019]?t|cannot|shouldn['\u2019]?t|mustn['\u2019]?t|"
    r"isn['\u2019]?t|aren['\u2019]?t|wasn['\u2019]?t|weren['\u2019]?t|haven['\u2019]?t|hasn['\u2019]?t|hadn['\u2019]?t|"
    r"reject(?:ed|ing)?|declin(?:e|ed|ing)|den(?:y|ied|ying)|"
    r"cancel(?:led|ed|ing)?|abort(?:ed|ing)?|refus(?:e|ed|ing)|"
    r"disapprov(?:e|ed|ing)|unapprov(?:ed)?|disallow(?:ed|ing)?|veto(?:ed|ing)?|"
    r"forbid(?:den|ding)?|prohibit(?:ed|ing)?|ban(?:ned|ning)?|block(?:ed|ing)?|prevent(?:ed|ing)?|"
    r"oppos(?:e|ed|ing)|object(?:ed|ing)?|avoid(?:ed|ing)?|refrain(?:ed|ing)?|"
    r"stop(?:ped|ping)?|halt(?:ed|ing)?|against|defer(?:red|ring)?|postpone(?:d|ing)?|"
    r"delay(?:ed|ing)?|wait(?:ed|ing)?|hold(?:ing)?|pause(?:d|ing)?|skip(?:ped|ping)?|park(?:ed|ing)?|"
    r"later|pending|without|neither|nor|except|exclud(?:e|ed|ing)|"
    r"revert(?:ed|ing)?|rollback|roll\s+back|undo(?:ing)?|"
    r"maybe|perhaps|unsure|uncertain|doubt(?:ful)?|hesitat(?:e|ed|ing)|reconsider(?:ing)?|"
    r"unless|until|away\s+from|instead\s+of|rather\s+than|off\s+of)\b|"
    r"\b(?:move|get|switch|stay|keep|take|pull)\s+off\b|"
    r"\bbefore\s+(?:switching|moving|changing|using|launching|routing|resuming)\b|"
    r"\b(?:keep|stay\s+(?:on|with)|leave)\s+(?:the\s+)?(?:current|existing|same|old|prior|it|as\s+is)\b)",
    re.I,
)
_OWNER_WORDS_REFUSAL_RE = re.compile(
    r"^(?:no|nope|nah|never|cancel|stop|do\s+not|don['\u2019]?t)\b|"
    r"\b(?:do\s+not|don['\u2019]?t|never|not)\s+(?:switch|change|move|run|resume|use\s+this)\b",
    re.I,
)
_OWNER_WORDS_TARGET_PAT = (
    r"(?:agy-(?:opus|sonnet|gemini)|"
    r"(?:claude|gpt|gemini)-[a-z0-9-]+(?:\.[a-z0-9-]+)*|"
    r"codex|claude|antigravity|agy|"
    r"astra|sol|neon|terra|opus|sonnet|helium|hydrogen|fable|haiku|luna)"
)
_OWNER_WORDS_REDIRECT_RE = re.compile(
    rf"^(?:stop\s+using|no\s+more|never\s+mind)\s+({_OWNER_WORDS_TARGET_PAT})"
    r"(?:\s*(?:[.,;]|[-—–])\s*(?:(?:and|then)\s+)?|\s+(?:and(?:\s+then)?|then)\s+)"
    rf"(?:use|switch\s+to|move\s+to|run\s+on)\s+({_OWNER_WORDS_TARGET_PAT})"
    r"(?:(?:\s*,\s*|\s+)(?:please|instead|now))*\s*[.!?]*$",
    re.I,
)
# Statements of fact that use a refusal or condition word. Each must be a whole clause, so "no limits until Friday",
# "only if ..." and "no" on its own are still judged.
_OWNER_FACT_RE = re.compile(
    r'(?:^|(?<=[.,;!]))\s*(?:no\s+(?:limits?|limitations?|restrictions?)|'
    r'only\s+(?:the\s+)?(?:claude|codex|antigravity|agy)\s+quota(?:\s+pool)?\s+is\s+(?:up|left|available))'
    r'\s*(?=[.,;!]|$)',
    re.I,
)
_DEFERRED_CONDITIONAL_CORE = (
    r'\b(?:if|when|whenever|once|after|afterwards?|before|until|till|unless|only|'
    r'provided(?:\s+that)?|assuming(?:\s+that)?|as\s+long\s+as|in\s+case|'
    r'on\s+condition|contingent|depending|subject\s+to|pending|'
    r'defer(?:red|ring)?|postpon(?:e|ed|ing)?|later|tomorrow|tonight|soon|eventually|'
    r'next\s+(?:time|week|month|year|day|morning|afternoon|evening|night|sprint|release|cycle|session|turn|run)|'
    r'monday|tuesday|wednesday|thursday|friday|saturday|sunday|weekend)\b'
)
_OWNER_CONDITIONAL_RE = re.compile(
    _DEFERRED_CONDITIONAL_CORE + r'|\b(?:should|would|could|might|may|will|shall)\b',
    re.I,
)
_QUESTION_CONDITIONAL_RE = re.compile(_DEFERRED_CONDITIONAL_CORE, re.I)
_OWNER_AFFIRMATIVE_RE = re.compile(
    r'\b(?:yes|yep|yeah|ok|okay|approve|approved|confirm|confirmed|go\s+ahead|'
    r'proceed|switch(?:\s+to)?|use|allow|authorized?|grant(?:ed)?|agreed?|lgtm|do\s+it|'
    r'put|move|launch|run|escalate|set|change)\b',
    re.I,
)
from om_orca_names import COORDINATOR_TAB_PREFIXES as _COORDINATOR_TAB_PREFIXES
_COORDINATOR_WORD_PAT = '(?:' + '|'.join(re.escape(p.lower()) for p in _COORDINATOR_TAB_PREFIXES) + ')'
_COORDINATOR_ROLE_RE = re.compile(rf'\b{_COORDINATOR_WORD_PAT}s?\b', re.I)
_COORDINATOR_SPEAKER_RE = re.compile(
    rf'\b{_COORDINATOR_WORD_PAT}s?\b\s*(?:asks?|asking|says?|said|requests?|requesting|notes?|reports?|:)',
    re.I,
)
_COORDINATOR_TARGET_CLAUSE_RE = re.compile(
    r'(?:\b(?:switch(?:ing)?|chang(?:e|ing)|mov(?:e|ing)|replac(?:e|ing)|re-?route|routing|override|'
    r'pin(?:ning)?|put(?:ting)?|launch(?:ing)?|run(?:ning)?|escalat(?:e|ing)|set(?:ting)?|'
    r'approv(?:e|ed|ing)|confirm(?:ed|ing)?|authoriz(?:e|ed|ing))\s+'
    rf'(?:(?:#[0-9]+|[a-z0-9._/-]+)\s+){{0,3}}{_COORDINATOR_WORD_PAT}s?\b|'
    rf'\b{_COORDINATOR_WORD_PAT}(?:\'s|\u2019s)?\s+(?:route|model|seat|pane|switch|tier|session|job)\b|'
    rf'\b{_COORDINATOR_WORD_PAT}s?\b\s+(?:to|on|onto|from|using|with|->|=>)\b|'
    rf'\b(?:for|on)\s+(?:(?:#[0-9]+|[a-z0-9._/-]+)\s+){{0,3}}{_COORDINATOR_WORD_PAT}s?\b)',
    re.I,
)
_OTHER_ROLE_RE = re.compile(
    r'\b(?:reviewer|review|builder|implementer|scout|designer|worker|challenger|analyst|director|subagent|helper|hermes|bot|relay|daemon)\b',
    re.I,
)
_LEAD_TARGET_RE = re.compile(
    r"\b(?:for\s+(?:the\s+)?lead|lead(?:'s|\u2019s)?\s+(?:route|model|seat|switch|pane)|"
    r"(?:switch|move|put|set|change|run|use)(?:ing)?\s+(?:the\s+)?lead)\b",
    re.I,
)
_COORDINATOR_SWITCH_ACTION_RE = re.compile(
    r'\b(?:switch(?:ing)?|chang(?:e|ing)|mov(?:e|ing)|replac(?:e|ing)|route|re-?route|override|pin(?:ning)?|'
    r'us(?:e|ing)|run(?:ning)?|put(?:ting)?|launch(?:ing)?|escalat(?:e|ing)|set(?:ting)?)\b',
    re.I,
)
_FROM_TO_CLAUSE_RE = re.compile(r'\bfrom\b(.+?)\b(?:to|onto|into)\b(.+)', re.I | re.S)
_NEGATIVE_ROUTE_PREFIX_RE = re.compile(
    r'(?:^|[\s(,;:])(?:from|off(?:\s+of)?|away\s+from|instead\s+of|rather\s+than|'
    r'without|except|exclud(?:e|ing)|avoid(?:ing)?|not|no|never|skip(?:ping)?|drop(?:ping)?|leave|leaving)\s+(?:the\s+)?\Z',
    re.I,
)
_ROUTE_TOKEN_END = r'(?![a-z0-9_/-]|\.[a-z0-9])'
_ISSUE_REF_RE = re.compile(
    r'(?:(?<![A-Za-z0-9_-])(?:[A-Za-z0-9._/-]+)?#|(?<![A-Za-z0-9_-])issue[- ])([1-9][0-9]{0,6})(?![A-Za-z0-9_-])',
    re.I,
)
_POD_ASSIGNMENT_DISPLAY_SETTLED_RE = re.compile(
    r'^a[1-9][0-9]*\s+\S+\s+(?:\(follows a[1-9][0-9]*\)\s+)?(?:void(?:\s+\(refused\))?|'
    r'accepted\s+\((?:integrated|read|discarded),\s+(?:succeeded|failed|unknown)\))(?::|\Z)',
)
_POD_ASSIGNMENT_DISPLAY_UNACCEPTED_RE = re.compile(
    r'^(a[1-9][0-9]*) (implement|investigate|review)(?: \(follows a[1-9][0-9]*\))? '
    r'(?:not read|finished, not accepted):',
)
_ROUTE_SWITCH_CUE_RE = re.compile(
    rf'\b(?:route|switch|{_COORDINATOR_WORD_PAT}|model|neon|sol|astra|opus|sonnet|fable|terra|helium|hydrogen|codex|antigravity|claude)\b',
    re.I,
)
_CLOSED_RUN_STATES = frozenset({
    'closed', 'completed', 'done', 'ended', 'failed', 'cancelled', 'canceled', 'abandoned', 'stopped', 'retired',
})
_ACTIVE_WORK_STATES = frozenset({
    'running', 'working', 'busy', 'pending', 'dispatched', 'in_progress', 'active', 'queued', 'open', 'waiting',
})
DESIGNER_RECORD_SCHEMA = 'ce-designer-launch/v1'
COORDINATOR_RECORD_SCHEMA = 'ce-coordinator-launch/v2'
LEGACY_COORDINATOR_RECORD_SCHEMA = 'ce-coordinator-launch/v1'
COORDINATOR_HANDOFF_SCHEMA = 'ce-coordinator-handoff/v1'
COORDINATOR_HANDOFF_TTL = 60.0
_HANDOFF_TICKET_RE = re.compile(r'[0-9a-f]{32}\Z')
_COORDINATOR_HANDOFF_KEYS = frozenset({
    'schema', 'ticket', 'boot_id', 'expires_at', 'worktree',
    'route', 'executable', 'exception_card', 'title', 'terminal',
})
COORDINATOR_DISPLAY_MODEL_MAX = 100
COORDINATOR_RECEIPT_TIMEOUT = 10.0
COORDINATOR_RECEIPT_POLL_SECONDS = 0.25
COORDINATOR_RECEIPT_MAX_POLLS = 40
COORDINATOR_RECEIPT_CALL_TIMEOUT = 5.0
COORDINATOR_AGY_AGENT_PREFIX = 'ce-coordinator-'
COORDINATOR_AGY_AGENT_RE = re.compile(r'ce-coordinator-[0-9a-f]{16}\Z')
COORDINATOR_AGY_ALLOWED_TOOLS = ('read_file', 'write_file', 'edit_file', 'run_command', 'manage_task')
COORDINATOR_AGY_DENY_RULES = ('mcp(*)', 'read_url(*)', 'execute_url(*)')
COORDINATOR_AGY_CUSTOMIZATION_DIRS = ('.agents', '.agent', '_agents', '_agent')
COORDINATOR_AGY_PROBE_TIMEOUT = 10.0
COORDINATOR_AGY_MIRROR_MAX_BYTES = 128 * 1024
COORDINATOR_RESUME_WAIT_MS = 30000
COORDINATOR_RESUME_POD_STATUS_TIMEOUT = 25.0
COORDINATOR_EXIT_TIMEOUT = 10.0
COORDINATOR_FENCE_WAIT_MS = 15000
COORDINATOR_RESUME_CALL_TIMEOUT = 35.0
COORDINATOR_PROMPT_SUBMIT_WAIT_SECONDS = 30
COORDINATOR_PROMPT_SUBMIT_TIMEOUT = 40.0
COORDINATOR_AGY_NOTICE_DISMISS_ATTEMPTS = 2
COORDINATOR_AGY_NOTICE_POLL_SECONDS = 0.25
COORDINATOR_PROMPT_DISTINCT_CODES = frozenset({
    'prompt_not_taken', 'agy_notice_not_dismissed', 'agy_pane_busy',
})
COORDINATOR_PRE_SUBMISSION_PROMPT_ERRORS = frozenset({
    'agy_notice_not_dismissed', 'agy_notice_dismiss_failed',
    'agy_notice_deadline_expired', 'agy_pane_busy', 'prompt_deadline_expired',
})
COORDINATOR_QUOTA_TIMEOUT = 15.0
COORDINATOR_PANES_SCAN_TIMEOUT = 15.0
_UNSET = object()
DESIGNER_TOPOLOGIES = ('child_worktree', 'same_worktree', 'same_folder')
DIRECTOR_CAPABILITY_PROOF = frozenset({'dev.roles.start', 'dev.reboot'})
CHALLENGER_PROFILE = 'challenger'
PLAN_REVIEW_MAX_BYTES = 512 * 1024
BRIEF_FILE_MAX_BYTES = 64 * 1024
RUN_LIST_PAGE_LIMIT = 100
RUN_LIST_MAX_PAGES = 20
ACTIVE_DISPATCH_STATES = frozenset({
    'active', 'running', 'dispatched', 'in_progress', 'starting', 'ready', 'waiting', 'working',
})
SETTLED_DISPATCH_STATES = frozenset({
    'completed', 'failed', 'succeeded', 'stopped', 'abandoned', 'cancelled',
    'released', 'releasing', 'reclaimable', 'release_pending', 'release_unknown',
})
DESIGNER_PERMANENT_BRIEF_HEADER = (
    'Retained Designer seat (NOT collect mode):\n'
    '- You stay open while planning, or for one post-plan batch (including its fix rounds, Analyst check and '
    'publish, and carry list) under this Analyst.\n'
    '- Use the [j3w1 Theme](https://claude.ai/artifact/AcZdVeyAGUPwQCNfQQa2dX) by default for every artifact '
    'or page about os or OS. The j3w1 theme is dark only and has no light mode. '
    'Use another theme only when j3w1 names it.\n'
    '- Wait for the Analyst\'s explicit retention/readiness confirmation message on this dispatch before '
    'reporting design work.\n'
    '- Report progress and design updates with:\n'
    '    orca orchestration send --type status --subject "Designer update" --body "SUMMARY" --json\n'
    '  or reply on thread with:\n'
    '    orca orchestration reply --id MESSAGE_ID --body "SUMMARY" --json\n'
    '  then end your turn and wake on mail.\n'
    '- Note on Pod\'s standard implementer `worker_done` block below: do NOT send collect-mode `worker_done` '
    'for progress or design rounds (it schedules automatic release). Reserve `worker_done` ONLY for '
    'Director-authorized closure of this seat.\n\n'
)
REFUSAL_HINTS = {
    'coordinator_mcp_scope_unenforceable': 'OS could not prove isolated zero-MCP/no-browser Antigravity coordinator launch.',
    'coordinator_exception_required': 'Coordinator launches need no owner card; --exception was supplied with an unapproved or malformed card ID.',
    'coordinator_exception_receipt_unproved': 'The approved launch could not record its receipt and mark the Orca tab.',
    'coordinator_launch_unproved': 'Start a direct Coordinator with `--worktree WT` so the launcher owns the newly created Orca pane and its single-use handoff.',
    'coordinator_quota_unreadable': 'Provider quota could not be verified; refusing to guess availability.',
    'coordinator_no_eligible_route': 'No step in the reserved coordinator fallback chain is currently eligible '
    '(Standard: Neon med -> Astra med -> Opus med; Complex: Neon high -> Astra high -> Opus high).',
    'coordinator_active': 'An active or booting coordinator is already present in this worktree; refusing to displace it or create a duplicate pane.',
    'coordinator_tabs_unseen': 'This worktree has a tab that Watch has not looked at, so Watch started no coordinator.',
    'coordinator_old_tab_open': 'An old coordinator tab in this worktree could not be closed, so no second one was opened.',
    'reserved_role_worktree': 'This worktree or branch belongs to a reserved standing role (Director, Lead, or Analyst); coordinators never run or reuse panes there.',
    'coordinator_objective_missing': 'No open Pod objective was found for this worktree.',
    'coordinator_non_quota_failure': 'The prior coordinator failure is neither a provider quota refusal nor a supported content refusal; inspect it rather than switching providers automatically.',
    'coordinator_refused_provider_unknown': 'A coordinator refusal was recorded, but the refused provider could not be identified; inspect before switching or restarting.',
    'coordinator_refused_provider_mismatch': 'The supplied refusal provider or reason contradicts the coordinator pane or stored launch receipt; refusing to remap silently.',
    'coordinator_resume_unconfirmed': 'The replacement coordinator pane did not publish a verified live launch receipt; inspect the retained pane before retrying or sending pod resume.',
    'coordinator_start_unconfirmed': 'The newly started coordinator pane did not publish a verified live launch receipt; inspect the retained pane before retrying or sending an objective.',
    'coordinator_prompt_unconfirmed': 'The newly started coordinator pane published a verified live launch receipt, but the initial Deliver #N prompt was not confirmed; inspect the retained pane before retrying.',
    'coordinator_replace_failed': 'Could not cleanly close the idle or refused coordinator pane before launching a replacement.',
    'coordinator_lock_busy': 'Another coordinator launch or resume is already in progress for this worktree.',
    'lead_authority_required': 'Only the verified live repository lead may order a coordinator route switch.',
    'coordinator_route_invalid': 'Provide a valid canonical AGENT/MODEL/EFFORT coordinator route (Haiku and Luna are refused).',
    'coordinator_route_disabled': 'The requested route is disabled, unknown, or unreadable in Pod config/registry.',
    'coordinator_owner_evidence_required': 'A coordinator route outside the reserved tier chain requires a verified --owner-card oq-... or explicit --words from j3w1.',
    'coordinator_owner_evidence_invalid': 'Supply either one valid --owner-card oq-<24 hex> or bounded non-empty, non-secret --words (not both).',
    'coordinator_run_standing': "This objective's Orca Run belongs to a Director, lead or Analyst seat; a coordinator start would take it from that seat.",
    'coordinator_owner_card_unverified': 'The supplied --owner-card could not be verified as answered/approved in OS.',
    'seat_browser_scope_fixed': 'Coordinator and Analyst launches use the declared browser scope for their seat.',
    'analyst_root_invalid': (
        'Verify the permanent local Analysts root (/home/j3w1/.local/share/ce-dev-analysts) is a real '
        'directory owned by j3w1 with exact mode 0700 (no symlink, no .git) and registered once in local '
        'Orca as a kind=folder project via `orca repo list --environment local --json` with a valid local '
        'Lab root workspace; never create, recreate, or rename the project or its Lab root workspace.'
    ),
    'analyst_workspace_invalid': (
        'Every Analyst runs in its own non-root native workspace inside the permanent local Analysts '
        'folder project (shared ROOT cwd /home/j3w1/.local/share/ce-dev-analysts with its own non-root '
        'worktree.id and instanceId, parented directly under the local Lab root workspace, display '
        '"<task-slug>" with explicit validated --repo/--task; never a repository Git worktree, never the '
        'Lab root/main workspace, never a subpath/cd workaround, never parented under Lead, Director, a '
        'repo, or an unrelated/stale/missing parent, and never reusing a workspace for two Analysts).'
    ),
    'pod_folder_support_missing': (
        'Installed Pod lacks non-Git folder no-delivery support (`pod config --json` must emit literal '
        '`capabilities.folder_no_delivery: true`). Upgrade Pod before launching or dispatching in an '
        'Analyst folder workspace.'
    ),
    'analyst_placement_unknown': (
        'Legacy pre-migration Analyst worktree placement could not be verified via '
        '`orca worktree ps --environment local --json`.'
    ),
    'analyst_terminal_unknown': 'Run from the exact connected local Orca terminal for the registered Analyst folder workspace.',
    'analyst_run_foreign': 'This terminal is bound to another Run; open a fresh Analyst terminal or recheck `orca orchestration run-current --environment local --json`.',
    'analyst_run_unknown': 'Could not verify the local native Run binding via `orca orchestration run-current --environment local --json`.',
    'analyst_pod_open_failed': 'Could not verify or open the Analyst no-delivery Pod objective bound to its exact folder workspace and Run; inspect `pod status --all --json`.',
    'analyst_pod_objective_closed': 'The bound Analyst Pod objective has ended. A fresh Analyst seat is needed.',
    'analyst_launch_unverified': (
        'The named Analyst terminal has no verified live Analyst launch record in its local workspace '
        '(or an existing `.analyst` record is stale/unreadable). For a pre-record legacy Analyst with '
        'no `.analyst` record, pass `--legacy-analyst` from the verified standing Director.'
    ),
    'director_authority_required': (
        'Run this command from the verified live standing Director terminal bound to its own Run '
        'and current protected Director identity.'
    ),
    'analyst_retitle_unverified': (
        'Provide the exact handle of a live local Lab Analyst with a matching protected launch receipt and Run.'
    ),
    'analyst_retitle_conflict': 'The workspace is busy, has conflicting Analyst records, or the seat or receipt changed.',
    'designer_bind_invalid': (
        'Provide two distinct live local Orca terminal handles (separate panes/incarnations): '
        '`--analyst TERM_A --designer TERM_B [--legacy-analyst]`.'
    ),
    'designer_record_conflict': (
        'A contradictory Designer launch record already exists at that workspace/terminal path; '
        'never silently overwrite it. Inspect the live terminals and existing `.designer` record first.'
    ),
    'designer_profile_unknown': (
        'Expected a configured Pod `implement` profile (default `ui-design`); inspect `pod config --json`.'
    ),
    'designer_route_refused': (
        'Default Designer launches stay on `codex/gpt-6.3-astra/high` (`ui-design`), direct Claude (`claude/*`), '
        'or Antigravity Claude (`antigravity/claude-*`) (never overriding an incompatible owner Pin); '
        'choose a Designer profile (`ui-design`/`ui-light`), clear an incompatible Pin, or pass '
        '`--route AGENT/MODEL/EFFORT --reason TEXT`.'
    ),
    'designer_dispatch_failed': 'Pod did not start the Designer worker; inspect `pod status --json` before retrying.',
    'designer_keep_open_unproved': (
        'Designer worker was started, but active durable retention could not be proved; do not spawn a duplicate. '
        'Inspect `orca orchestration worker-show --environment local --dispatch <dispatch> --full --json` and run '
        '`orca orchestration worker-keep-open --environment local --dispatch <dispatch> --full --json`.'
    ),
    'designer_confirmation_unproved': (
        'Designer worker is retained, but readiness/retention confirmation could not be delivered; do not spawn a duplicate. '
        'Send confirmation manually to the exact active dispatch via `orca orchestration send --environment local ...`.'
    ),
    'designer_placement_unproved': (
        'Designer worker was started, but exact native placement inside the Analyst workspace could not be proved; '
        'do not spawn a duplicate. Inspect `orca worktree show --environment local` and `orca orchestration worker-show`.'
    ),
    'plan_path_refused': (
        'Plan and brief paths must be existing non-symlink bounded regular files inside this Analyst\'s '
        'exact evidence directory (`~/evidence/<project>/analysts/<task>/` or verified recorded evidence_dir).'
    ),
    'challenger_route_refused': (
        'Challenger plan review requires an eligible route from the challenger profile chain in a fresh session '
        '(never overriding an incompatible owner Pin or reusing the author session). Inspect `pod config --json`.'
    ),
    'challenger_dispatch_failed': 'Pod did not start the Challenger plan-review helper; inspect `pod status --json`.',
}


class Refused(Exception):
    """Coded refusal; never include input, an environment value or provider output in an error."""

    def __init__(self, code, *, detail=None):
        super().__init__(code)
        self.code = code
        self.detail = detail
        self.nothing_started = False    # True when an open old tab stopped the start: a later try may start it.


def boottime():
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def boot_id():
    return pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip()


def identity(pid, *, proc=pathlib.Path('/proc'), live=True):
    fields = (proc / str(pid) / 'stat').read_text()[:4096].rpartition(')')[2].split()
    if len(fields) < 20 or live and fields[0] in ('Z', 'X') or not fields[19].isdecimal():
        raise Refused('process_unknown')
    return {'pid': pid, 'start_ticks': fields[19]}


_INT32_MIN = -(1 << 31)
_INT32_MAX = (1 << 31) - 1
_PID_T_MAX = _INT32_MAX
_UINT64_MAX = (1 << 64) - 1
_PROC_UINT_RE = re.compile(r'(?:0|[1-9][0-9]{0,23})\Z')


def _valid_start_ticks(value):
    return (isinstance(value, str) and _PROC_UINT_RE.fullmatch(value) is not None
            and int(value) <= _UINT64_MAX)


def _identity(value):
    return (isinstance(value, dict) and set(value) == {'pid', 'start_ticks'}
            and type(value['pid']) is int and 1 < value['pid'] <= _PID_T_MAX
            and _valid_start_ticks(value['start_ticks']))


def allowed_argv(argv, *, worktree=None):
    """Validate coordinator provider argv shapes (Codex, isolated Antigravity, & Claude with MCP-deny flags)."""
    import shlex
    if (not isinstance(argv, list) or not 2 < len(argv) <= 32 or any(not isinstance(a, str) or not a or '\0' in a
            or len(a) > 16384 for a in argv) or not os.path.isabs(argv[0])):
        return False
    agent = pathlib.Path(argv[0]).name
    if agent == 'codex':
        from om_roles_thin import without_codex_folder_args
        base = without_codex_folder_args(argv, worktree)
        if base != argv and tuple(base[-len(CODEX_NO_MCP_FLAGS):]) != CODEX_NO_MCP_FLAGS:
            return False
        argv = base
    flag_count = len(CODEX_NO_MCP_FLAGS)
    if agent == 'codex' and argv[1:2] == ['resume']:
        if len(argv) not in (9, 9 + flag_count) or not UUID.fullmatch(argv[2]):
            return False
        argv = [argv[0], *argv[3:]]
    if argv[1:2] != ['--model'] or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,119}', argv[2]):
        return False
    if agent == 'codex' and len(argv) in (7, 7 + flag_count) and argv[3] == argv[5] == '--config':
        if len(argv) == 7 + flag_count and tuple(argv[7:]) != CODEX_NO_MCP_FLAGS:
            return False
        try:
            return (re.fullmatch(r'model_reasoning_effort="(?:low|medium|high|xhigh|max)"', argv[4]) is not None
                    and argv[6].startswith('tui.status_line=') and json.loads(argv[6].split('=', 1)[1]) == FOOTER)
        except (ValueError, TypeError, RecursionError):
            return False
    if agent == 'agy' and len(argv) in (7, 9) and argv[3] == '--agent' and argv[5] == '--settings':
        if COORDINATOR_AGY_AGENT_RE.fullmatch(argv[4]) is None:
            return False
        # Seats started before --gemini_dir have no such option: their settings folder was a private mount.
        if len(argv) == 9 and (argv[7] != '--gemini_dir' or not os.path.isabs(argv[8])
                               or os.path.normpath(argv[8]) != argv[8]
                               or pathlib.Path(argv[8]).name != _agy_seat_name(argv[4])):
            return False
        try:
            settings = json.loads(argv[6])
            if not isinstance(settings, dict):
                return False
            if 'permissions' not in settings or not set(settings) <= {'permissions', 'trustedWorkspaces', 'showFeedbackSurvey'}:
                return False
            if 'showFeedbackSurvey' in settings and settings['showFeedbackSurvey'] is not False:
                return False
            perms = settings.get('permissions')
            deny = perms.get('deny') if isinstance(perms, dict) else None
            if not (isinstance(deny, list) and all(isinstance(rule, str) for rule in deny)
                    and set(COORDINATOR_AGY_DENY_RULES) <= set(deny)):
                return False
            if 'trustedWorkspaces' in settings:
                trusted = settings['trustedWorkspaces']
                if (not isinstance(trusted, list) or len(trusted) != 1
                        or not isinstance(trusted[0], str) or not 1 <= len(trusted[0]) <= 4096
                        or not os.path.isabs(trusted[0]) or '\0' in trusted[0]
                        or os.path.normpath(trusted[0]) != trusted[0]):
                    return False
                try:
                    direct_worktree(trusted[0])
                except (ValueError, KeyError, TypeError):
                    return False
            return True
        except (ValueError, TypeError, AttributeError, RecursionError):
            return False
    if (agent != 'claude' or len(argv) not in (11, 16) or argv[3] != '--effort' or argv[4] not in
            ('low', 'medium', 'high', 'xhigh', 'max') or argv[5] != '--name' or len(argv[6]) > 200
            or argv[7] not in ('--resume', '--session-id') or not UUID.fullmatch(argv[8]) or argv[9] != '--settings'):
        return False
    if len(argv) == 16 and tuple(argv[11:]) != CLAUDE_NO_MCP_FLAGS:
        return False
    try:
        settings = json.loads(argv[10])
        callback = settings['statusLine']
        words = shlex.split(callback['command'])
        return (set(settings) in ({'statusLine'}, {'statusLine', 'promptSuggestionEnabled'})
                and settings.get('promptSuggestionEnabled', False) is False
                and set(callback) == {'type', 'command', 'refreshInterval'}
                and callback['type'] == 'command' and callback['refreshInterval'] in STATUSLINE_INTERVALS
                and words[:4] == ['/usr/bin/python3', '-I', '-c', STATUS_BOOT])
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return False


def process_arguments(proc):
    with (proc / 'cmdline').open('rb') as stream:
        raw = stream.read(16385)
    if len(raw) > 16384 or not raw.endswith(b'\0'):
        raise Refused('analyst_route_unknown')
    return [os.fsdecode(arg) for arg in raw[:-1].split(b'\0')]


def direct_worktree(worktree):
    import om_core as c
    from om_roles_thin import identity as role_identity

    project, task = pathlib.Path(worktree).relative_to(c.HOME / 'worktrees').parts
    role_identity('lead', project)
    return project, c.name(task)


def analysts_root():
    import om_core as c

    return c.HOME.joinpath(*ANALYSTS_ROOT_REL)


RESERVED_ROLE_TASKS = frozenset({'director', 'lead'})
RESERVED_ROLE_BRANCHES = frozenset({DIRECTOR_BRANCH, 'orca/ce-director', 'orca/ce-lead'})


def is_reserved_role_branch(branch) -> bool:
    if not isinstance(branch, str) or not branch.strip():
        return False
    norm = branch.strip()
    if norm.startswith('refs/heads/'):
        norm = norm[len('refs/heads/'):]
    return norm.startswith('os/') or norm in RESERVED_ROLE_BRANCHES


def _git_current_branch(worktree) -> str | None:
    """Best-effort pure-file read of the checked-out branch name for `worktree` (no subprocess)."""
    try:
        wt_path = pathlib.Path(worktree)
        dot_git = wt_path / '.git'
        info = os.lstat(dot_git)
        if stat.S_ISLNK(info.st_mode):
            return None
        if stat.S_ISDIR(info.st_mode):
            head_path = dot_git / 'HEAD'
        elif stat.S_ISREG(info.st_mode) and info.st_size <= 4096:
            raw_gitdir = dot_git.read_text(encoding='utf-8', errors='replace').strip()
            if not raw_gitdir.startswith('gitdir:'):
                return None
            target = raw_gitdir[len('gitdir:'):].strip()
            if not target:
                return None
            git_dir = pathlib.Path(target)
            if not git_dir.is_absolute():
                git_dir = wt_path / git_dir
            head_path = git_dir / 'HEAD'
        else:
            return None
        head_info = os.lstat(head_path)
        if not stat.S_ISREG(head_info.st_mode) or head_info.st_size > 4096:
            return None
        head_text = head_path.read_text(encoding='utf-8', errors='replace').strip()
    except (OSError, ValueError):
        return None
    if head_text.startswith('ref:'):
        ref = head_text[len('ref:'):].strip()
        if ref.startswith('refs/heads/'):
            return ref[len('refs/heads/'):] or None
        return ref or None
    return None


def reserved_role_worktree_reason(
    worktree,
    *,
    branch=None,
    worktrees_root=None,
    analysts_dir=None,
    check_git: bool = False,
) -> str | None:
    """Return a refusal detail if `worktree` or `branch` belongs to a reserved standing role
    (Director, Lead, or Analyst workspace), else None."""
    import om_core as c

    if is_reserved_role_branch(branch):
        return f'Branch {branch} is a reserved standing-role branch.'
    raw = str(worktree).strip() if isinstance(worktree, (str, pathlib.Path)) else ''
    if raw.startswith('path:'):
        raw = raw[5:].strip()
    if raw:
        candidates = [pathlib.Path(os.path.normpath(raw))]
        with contextlib.suppress(OSError):
            real = os.path.realpath(raw)
            if real and real != str(candidates[0]):
                candidates.append(pathlib.Path(real))
        a_roots = []
        for a_root in (analysts_dir, analysts_root()):
            if a_root is not None:
                a_path = pathlib.Path(os.path.normpath(str(a_root)))
                if a_path not in a_roots:
                    a_roots.append(a_path)
                with contextlib.suppress(OSError):
                    a_real = pathlib.Path(os.path.realpath(str(a_path)))
                    if a_real not in a_roots:
                        a_roots.append(a_real)
        wt_roots = []
        for w_root in (worktrees_root, c.HOME / 'worktrees'):
            if w_root is not None:
                w_path = pathlib.Path(os.path.normpath(str(w_root)))
                if w_path not in wt_roots:
                    wt_roots.append(w_path)
                with contextlib.suppress(OSError):
                    w_real = pathlib.Path(os.path.realpath(str(w_path)))
                    if w_real not in wt_roots:
                        wt_roots.append(w_real)
        for cand in candidates:
            for a_root in a_roots:
                if cand == a_root or a_root in cand.parents:
                    return f'Worktree {raw} is a reserved Analyst workspace.'
            for w_root in wt_roots:
                try:
                    rel = cand.relative_to(w_root)
                except ValueError:
                    continue
                if len(rel.parts) >= 2 and rel.parts[1] in RESERVED_ROLE_TASKS:
                    return f'Worktree {raw} is a reserved {rel.parts[1]} role worktree.'
        if check_git:
            git_branch = _git_current_branch(candidates[0])
            if is_reserved_role_branch(git_branch):
                return f'Worktree {raw} is on reserved standing-role branch {git_branch}.'
    return None


def _has_dot_git(dir_fd):
    try:
        os.lstat('.git', dir_fd=dir_fd)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def _validate_analysts_root_dir():
    """Verify the permanent local Analysts root is a real non-symlink j3w1-owned 0700 dir with no .git."""
    import om_core as c

    home = pathlib.Path(c.HOME)
    root = analysts_root()
    try:
        expected_uid = c.uidgid()[0]
        home_stat = os.lstat(home)
        if stat.S_ISLNK(home_stat.st_mode) or not stat.S_ISDIR(home_stat.st_mode):
            raise Refused('analyst_root_invalid')
        dir_fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except Refused:
        raise
    except (OSError, ValueError, KeyError, TypeError):
        raise Refused('analyst_root_invalid') from None
    try:
        for part in ANALYSTS_ROOT_REL:
            next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = next_fd
        info = os.fstat(dir_fd)
        if (not stat.S_ISDIR(info.st_mode)
                or info.st_uid != expected_uid
                or stat.S_IMODE(info.st_mode) != ANALYSTS_ROOT_MODE
                or _has_dot_git(dir_fd)):
            raise Refused('analyst_root_invalid')
    except Refused:
        raise
    except OSError:
        raise Refused('analyst_root_invalid') from None
    finally:
        os.close(dir_fd)
    return root


def _is_analysts_root_path(worktree):
    try:
        path = pathlib.Path(worktree)
        return path.is_absolute() and path == analysts_root()
    except (TypeError, ValueError):
        return False


def _is_under_analysts_root(worktree):
    try:
        path = pathlib.Path(worktree)
        if not path.is_absolute():
            return False
        path.relative_to(analysts_root())
        return True
    except (TypeError, ValueError):
        return False


def _validate_repo_and_task(repo, task):
    """Explicitly validate studied repository and task-slug inputs (never derived from path or tab title)."""
    import om_core as c
    from om_roles_thin import identity as role_identity

    if not isinstance(repo, str) or not isinstance(task, str):
        raise Refused('analyst_workspace_invalid')
    try:
        role_identity('lead', repo)
        clean_task = c.name(task)
    except (ValueError, KeyError, TypeError):
        raise Refused('analyst_workspace_invalid') from None
    if clean_task != task or not _is_registered_repo(repo):
        raise Refused('analyst_workspace_invalid')
    return repo, clean_task


def analyst_folder_display(repo, task):
    """Canonical Analyst topic string: exact '<repo> · <task-slug>'."""
    return f'{repo}{ANALYST_DISPLAY_SEP}{task}'


def _analyst_folder_display_matches(raw_display, repo, task, *, allow_legacy_composite=False):
    """Verify native Lab workspace displayName matches exact task-only `<task-slug>` (or legacy composite ONLY against a validated bound record)."""
    if (not isinstance(raw_display, str) or not raw_display
            or raw_display != raw_display.strip()
            or raw_display == ANALYSTS_ROOT_WORKSPACE_NAME):
        return False
    if raw_display == task:
        return True
    return bool(allow_legacy_composite and raw_display == analyst_folder_display(repo, task))


def parse_analyst_folder_display(label):
    """Parse legacy '<repo> · <task-slug>' display label for pre-migration Git compatibility only (never native Lab repo authority)."""
    if not isinstance(label, str) or not label or label == ANALYSTS_ROOT_WORKSPACE_NAME:
        return None
    if label.count(ANALYST_DISPLAY_SEP) != 1:
        return None
    repo, task = label.split(ANALYST_DISPLAY_SEP, 1)
    if not repo or not task or repo != repo.strip() or task != task.strip():
        return None
    try:
        return _validate_repo_and_task(repo, task)
    except Refused:
        return None


def validate_optional_analyst_notes_dir(repo, task):
    """Validate optional private notes dir ROOT/<repo>/<task-slug> if present (0700, real, no .git); never binding/cwd."""
    import om_core as c

    root = _validate_analysts_root_dir()
    try:
        expected_uid = c.uidgid()[0]
        dir_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except (OSError, ValueError, KeyError, TypeError):
        raise Refused('analyst_root_invalid') from None
    try:
        for part in (repo, task):
            try:
                next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
            except FileNotFoundError:
                return None
            os.close(dir_fd)
            dir_fd = next_fd
            info = os.fstat(dir_fd)
            if (not stat.S_ISDIR(info.st_mode)
                    or info.st_uid != expected_uid
                    or stat.S_IMODE(info.st_mode) != ANALYSTS_ROOT_MODE
                    or _has_dot_git(dir_fd)):
                raise Refused('analyst_workspace_invalid')
    except Refused:
        raise
    except OSError:
        raise Refused('analyst_workspace_invalid') from None
    finally:
        os.close(dir_fd)
    return root / repo / task


def analyst_folder_worktree(worktree, *, repo=None, task=None):
    """Strictly verify shared Analysts ROOT cwd and optional repo/task inputs; reject Git worktrees and subpaths."""
    import om_core as c

    path = pathlib.Path(worktree)
    if not path.is_absolute():
        raise Refused('analyst_workspace_invalid')
    try:
        path.relative_to(c.HOME / 'worktrees')
    except ValueError:
        pass
    else:
        raise Refused(
            'analyst_workspace_invalid',
            detail='Analysts run in non-root workspaces of the Analysts folder project (cwd=ROOT), never in a repository Git worktree.',
        )
    root = analysts_root()
    if path != root:
        if _is_under_analysts_root(path):
            raise Refused(
                'analyst_workspace_invalid',
                detail=f'Analysts run with shared ROOT cwd ({root}); subpath/cd workarounds are refused.',
            )
        raise Refused('analyst_workspace_invalid')

    validated_root = _validate_analysts_root_dir()
    if repo is not None or task is not None:
        val_repo, val_task = _validate_repo_and_task(repo, task)
        validate_optional_analyst_notes_dir(val_repo, val_task)
        return validated_root, val_repo, val_task
    return validated_root, None, None


def _require_analyst_folder(worktree, *, repo=None, task=None):
    """Typed folder placement pre-gate BEFORE any status path, projection, Run, Pod, or provider exec."""
    return analyst_folder_worktree(worktree, repo=repo, task=task)


def _valid_raw_workspace_id(value):
    return (isinstance(value, str) and 0 < len(value) <= 512 and value == value.strip()
            and value.isprintable() and not any(ch.isspace() for ch in value)
            and not value.startswith(FOLDER_SELECTOR_PREFIXES))


def _valid_instance_id(value):
    return isinstance(value, str) and INSTANCE_UUID.fullmatch(value) is not None


def _expected_folder_worktree_id(repo_id, root_str, inst):
    return f'{repo_id}::{root_str}::workspace:{inst}'


def _workspace_status_key(workspace_id):
    """Stable per-workspace status directory slug derived from native workspace ID (never path)."""
    if not _valid_raw_workspace_id(workspace_id):
        raise ValueError('Invalid native folder workspace ID.')
    return 'ws-' + hashlib.sha256(workspace_id.encode()).hexdigest()[:32]


def direct_claude_status(worktree, session, *, project=None, task=None):
    """Locate the existing status projection from a direct launch's workspace and session."""
    import om_core as c
    from om_roles_thin import identity as role_identity

    if project is not None or task is not None:
        if not isinstance(project, str) or not isinstance(task, str):
            raise ValueError('Invalid coordinator project/task.')
        role_identity('lead', project)
        if c.name(task) != task:
            raise ValueError('Invalid coordinator task.')
    else:
        project, task = direct_worktree(worktree)
    if not UUID.fullmatch(session):
        raise ValueError('Invalid coordinator session.')
    return project, {'status_task': task, 'status_nonce': session.replace('-', '')}


def _terminal_status_path(worktree, handle, suffix, *, workspace_id=None, allow_analysts_folder=False):
    from om_roles_thin import status_path

    if not isinstance(handle, str) or not HANDLE.fullmatch(handle):
        raise Refused('terminal_unknown')
    nonce = hashlib.sha256(handle.encode()).hexdigest()[:32]
    if allow_analysts_folder and _is_analysts_root_path(worktree):
        ws_key = _workspace_status_key(workspace_id)
        return status_path(ANALYSTS_STATUS_PROJECT, nonce, ws_key).with_suffix(suffix)
    project, task = direct_worktree(worktree)
    return status_path(project, nonce, task).with_suffix(suffix)


def analyst_status_path(worktree, handle, *, workspace_id=None):
    return _terminal_status_path(
        worktree, handle, '.analyst', workspace_id=workspace_id, allow_analysts_folder=True,
    )


def analyst_failure_status_path(worktree, handle, *, workspace_id=None):
    return _terminal_status_path(
        worktree, handle, '.analyst-failed', workspace_id=workspace_id, allow_analysts_folder=True,
    )


def analyst_early_failure_status_path(handle):
    from om_roles_thin import status_path

    identity = handle if handle and HANDLE.fullmatch(handle) else f'pid:{os.getpid()}'
    nonce = hashlib.sha256(identity.encode()).hexdigest()[:32]
    return status_path(ANALYSTS_STATUS_PROJECT, nonce, 'launch-failures').with_suffix('.analyst-failed')


def designer_status_path(worktree, handle, *, workspace_id=None):
    """Status-directory path for a source-native Designer launch record (`.designer`)."""
    return _terminal_status_path(
        worktree, handle, '.designer', workspace_id=workspace_id, allow_analysts_folder=True,
    )


def coordinator_status_path(worktree, handle):
    """Status-directory path for a direct Coordinator launch receipt (`.coordinator`)."""
    return _terminal_status_path(worktree, handle, '.coordinator')


def coordinator_handoff_path(worktree, handle):
    """Owner-private single-use launch handoff path for a freshly created Coordinator pane."""
    return _terminal_status_path(worktree, handle, '.coordinator-launch')


def coordinator_handover_path(worktree, handle):
    """Owner-private list of the refused work a route switch hands over from this coordinator pane (#1286)."""
    return _terminal_status_path(worktree, handle, '.coordinator-handover')


def coordinator_adopted_path(worktree, handle):
    """Owner-private adoption marker for a restored Coordinator pane (idempotent post-restart reuse)."""
    return _terminal_status_path(worktree, handle, '.coordinator-adopted')


def analyst_evidence_path(worktree, folder, *, project=None):
    """Resolve a project-relative directory without letting the record redirect outside its project."""
    import om_core as c
    from om_roles_thin import identity as role_identity

    if (not isinstance(folder, str) or not folder.isprintable()
            or any(part in ('', '.', '..') for part in folder.split('/'))):
        raise ValueError('Invalid Analyst evidence directory.')
    if project is not None:
        role_identity('lead', project)
    else:
        project, _ = direct_worktree(worktree)
    return c.HOME / 'evidence' / project / folder


def valid_analyst_topic(topic):
    return isinstance(topic, str) and 0 < len(topic) <= 120 and topic == topic.strip() and topic.isprintable()


def valid_analyst_topic_title(title):
    from om_redact import credential_literals

    return valid_analyst_topic(title) and not credential_literals(title)


def analyst_terminal_binding(terminal):
    keys = ('handle', 'incarnationId', 'worktreeId', 'worktreePath', 'tabId', 'leafId')
    values = {key: terminal.get(key) for key in keys}
    if (terminal.get('executionHostId') == 'local' and terminal.get('connected') is True
            and terminal.get('orphaned') is False and all(isinstance(v, str) and v for v in values.values())):
        return values
    raise Refused('analyst_terminal_unknown')


def analyst_workspace_topic(tree):
    label = tree.get('displayName') if isinstance(tree, dict) else None
    topic = label.removeprefix(ANALYST_LABEL) if isinstance(label, str) else ''
    return topic if valid_analyst_topic(topic) and label == ANALYST_LABEL + topic else None


def analyst_objective_matches(objective, topic):
    return isinstance(objective, str) and valid_analyst_topic(topic) and objective in (
        ANALYST_LABEL + topic, f'{topic} (Analyst)')


def analyst_workspace(terminal, inventory, parent_path, *, allow_main_parent=False):
    """Join a local non-main worktree and its exact native parent generation (optional parentless mode for Coordinators)."""
    from om_orca_names import _rows

    try:
        raw_trees = _rows(inventory, 'worktrees')
    except ValueError:
        return None, None
    local_trees = [row for row in raw_trees if isinstance(row, dict) and row.get('hostId') == 'local']
    trees = [row for row in local_trees if row.get('isMainWorktree') is False]
    child_id, child_path = terminal.get('worktreeId'), terminal.get('worktreePath')
    if not isinstance(child_id, str) or not child_id or not isinstance(child_path, str) or not child_path:
        return None, None
    if (sum(isinstance(row, dict) and row.get('worktreeId') == child_id for row in raw_trees) != 1
            or sum(isinstance(row, dict) and row.get('path') == child_path for row in raw_trees) != 1):
        return None, None
    children = [row for row in trees if row.get('worktreeId') == child_id and row.get('path') == child_path]
    if len(children) != 1:
        return None, None
    child, = children
    child_inst = child.get('worktreeInstanceId')
    if not isinstance(child_inst, str) or not child_inst:
        return None, None
    parent_pool = local_trees if allow_main_parent else trees
    if parent_path is None:
        parent_id, parent_inst = child.get('parentWorktreeId'), child.get('parentWorktreeInstanceId')
        if parent_id is None and parent_inst is None:
            return child, [child_inst, None, None]
        if (not isinstance(parent_id, str) or not parent_id or parent_id == child_id
                or sum(isinstance(row, dict) and row.get('worktreeId') == parent_id for row in raw_trees) != 1):
            return None, None
        parents = [row for row in parent_pool if row.get('worktreeId') == parent_id]
    else:
        if sum(isinstance(row, dict) and row.get('path') == parent_path for row in raw_trees) != 1:
            return None, None
        parents = [row for row in parent_pool if row.get('path') == parent_path]
    if len(parents) != 1:
        return None, None
    parent, = parents
    binding = [child_inst, parent.get('worktreeId'), parent.get('worktreeInstanceId')]
    if (all(isinstance(v, str) and v for v in binding)
            and [child.get('parentWorktreeId'), child.get('parentWorktreeInstanceId')] == binding[1:]):
        return child, binding
    return None, None


def _canonical_supported_agent(value):
    """Resolve an exact supported provider name or explicit om_agents alias to its canonical om_agents.AGENTS ID."""
    import om_agents

    if not isinstance(value, str) or not value or value != value.strip() or value != value.lower():
        return None
    canonical = om_agents.ALIASES.get(value, value)
    return canonical if canonical in om_agents.AGENTS else None


def _valid_clean_terminal_token(value, *, max_len=128, forbid_colon=False):
    """Reject empty, oversized, whitespace, control, or NUL text in terminal identity fields."""
    if (not isinstance(value, str) or not (0 < len(value) <= max_len)
            or value != value.strip() or '\0' in value or not value.isprintable()
            or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in value)):
        return False
    if forbid_colon and ':' in value:
        return False
    return True


def _folder_workspace_id_parts(worktree_id, root_str):
    """Parse exact non-root Analysts folder raw workspace ID `<proj_uuid>::<root_str>::workspace:<uuid>`."""
    if (not _valid_raw_workspace_id(worktree_id)
            or not isinstance(root_str, str) or root_str != str(analysts_root())):
        return None, None
    marker = f'::{root_str}::workspace:'
    if worktree_id.count(marker) != 1:
        return None, None
    proj_id, inst_from_id = worktree_id.split(marker, 1)
    if (not UUID.fullmatch(proj_id) or not _valid_instance_id(inst_from_id)
            or worktree_id != _expected_folder_worktree_id(proj_id, root_str, inst_from_id)):
        return None, None
    return proj_id, inst_from_id


_FOLDER_STATUS_MAX_BYTES = STATUS_FILE_MAX_BYTES
_FOLDER_STATUS_INT_MAX_DIGITS = 32
_FOLDER_STATUS_MAX_ENTRIES = 2048
_ANALYST_RECOVERY_ATTEMPT = 'analyst-recovery.pending'
_RETIRED = '.closed'     # The receipt of a seat that close-analyst finished: kept, and never recovered.


def _reject_duplicate_json_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate JSON key in folder launch receipt.')
        result[key] = value
    return result


def _bounded_folder_json_int(token):
    digits = token[1:] if token.startswith('-') else token
    if len(digits) > _FOLDER_STATUS_INT_MAX_DIGITS:
        raise ValueError('Oversized integer in folder launch receipt.')
    return int(token)


def _reject_nonfinite_json_constant(token):
    raise ValueError(f'Non-finite JSON constant in folder launch receipt: {token}')


def _finite_folder_json_float(token):
    value = float(token)
    if not math.isfinite(value):
        raise ValueError('Non-finite number in folder launch receipt.')
    return value


def _read_folder_status_entry(directory, name):
    import om_core as c

    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode)
                or info.st_uid != c.uidgid()[0]
                or (info.st_mode & 0o077)
                or info.st_nlink != 1
                or info.st_size > _FOLDER_STATUS_MAX_BYTES):
            raise ValueError('Unsafe folder launch receipt.')
        raw = stream.read(_FOLDER_STATUS_MAX_BYTES + 1)
    if len(raw) > _FOLDER_STATUS_MAX_BYTES or raw.startswith(b'\xef\xbb\xbf'):
        raise ValueError('Invalid folder launch receipt size or BOM.')
    text = raw.decode('utf-8', errors='strict')
    parsed = json.loads(
        text,
        object_pairs_hook=_reject_duplicate_json_pairs,
        parse_int=_bounded_folder_json_int,
        parse_float=_finite_folder_json_float,
        parse_constant=_reject_nonfinite_json_constant,
    )
    if not isinstance(parsed, dict):
        raise ValueError('Folder launch receipt must be a JSON object.')
    return parsed, raw


def _read_analyst_attempt(directory):
    try:
        return _read_folder_status_entry(directory, _ANALYST_RECOVERY_ATTEMPT)[0]
    except FileNotFoundError:
        return None


def _analyst_attempt_published(attempt, record):
    """The exact successor receipt is active, even if the provider exec has not completed."""
    return (attempt.get('terminal') == record.get('terminal')
            and attempt.get('route') == record.get('route')
            and attempt.get('scope') == record.get('analyst_scope', DEFAULT_ANALYST_SCOPE)
            and attempt.get('dispatcher') == record.get('dispatcher_role')
            and attempt.get('successor') == {'run': record.get('run'), 'objective': record.get('objective')})


def _analyst_attempt_expired(attempt, record, runtime, boot, *, no_tab, proc):
    """Whether a start attempt belongs to an earlier Orca start or boot and its process is proved gone.

    A reboot ends every process. In the same boot the provider it named, or its launcher by ticket, must be gone. An
    attempt of this very Orca start also ends when it opened no tab: its ticket is replaced, so it can never start late."""
    from om_roles_thin import _rebind_live_process

    if (attempt.get('kind') != 'fence_in_place' or attempt.get('stage') not in ('exiting', 'launching', 'published')
            or not _valid_boot_id(attempt.get('boot_id')) or not isinstance(attempt.get('runtime'), str)
            or (attempt['runtime'], attempt['boot_id']) == (runtime, boot)
            and not (attempt['stage'] == 'launching' and no_tab)):
        return False
    if attempt['boot_id'] != boot:
        return True
    if attempt['stage'] == 'launching':
        ticket = attempt.get('ticket')
        return bool(ticket) and not _launcher_alive(ticket, proc=proc)
    process = attempt.get('process') if attempt['stage'] == 'exiting' else record['process']
    if not _identity(process):
        return False
    live = _rebind_live_process(process['pid'], proc=proc)
    return live is None or live['start_ticks'] != process['start_ticks']


def _launcher_alive(ticket, *, proc):
    """Whether an owner process names this launch ticket. One that cannot be read counts as alive."""
    import om_core as c
    from om_admin_fam_pod import LauncherScan
    from om_roles_thin import _cmdline_holds_session, _rebind_live_process, is_phone_container_process

    scan = LauncherScan()
    for path in pathlib.Path(proc).iterdir():
        scan.entry()
        if not path.name.isdecimal() or int(path.name) <= 1:
            continue
        try:
            row = scan.call(_rebind_live_process, int(path.name), proc=pathlib.Path(proc))
            if row is None or row['uid'] != c.uidgid()[0] or is_phone_container_process(path, row, budget=scan):
                continue
            if _cmdline_holds_session(path / 'cmdline', ticket.encode(), budget=scan):
                return True
        except (OSError, ValueError):
            if scan.call(_rebind_live_process, int(path.name), proc=pathlib.Path(proc)) is not None:
                return True
    return False


def _read_folder_status_record(path, *, expected_directory=None):
    from om_roles_thin import status_directory

    target = pathlib.Path(path)
    directory = status_directory(target.parent)
    try:
        if (expected_directory is not None
                and not os.path.samestat(os.fstat(directory), os.fstat(expected_directory))):
            raise Refused('analyst_retitle_conflict')
        return _read_folder_status_entry(directory, target.name)
    finally:
        os.close(directory)


def _read_folder_status_json(path):
    """Read a protected folder receipt with bounded size and duplicate-key rejection."""
    return _read_folder_status_record(path)[0]


def folder_terminal_identity(terminal):
    """Validate one local non-root Analysts folder terminal purely from terminal inventory evidence."""
    if not isinstance(terminal, dict):
        return None
    try:
        binding = analyst_terminal_binding(terminal)
    except (Refused, AttributeError, TypeError):
        return None
    if (not HANDLE.fullmatch(binding['handle'])
            or not _valid_clean_terminal_token(binding['incarnationId'])
            or not _valid_clean_terminal_token(binding['tabId'], forbid_colon=True)
            or not _valid_clean_terminal_token(binding['leafId'], forbid_colon=True)):
        return None
    pane_key = binding['tabId'] + ':' + binding['leafId']
    if terminal.get('paneKey') is not None and terminal.get('paneKey') != pane_key:
        return None
    if terminal.get('branch') not in (None, '') or terminal.get('head') not in (None, ''):
        return None
    if terminal.get('isMainWorktree') is not None and terminal.get('isMainWorktree') is not False:
        return None
    proj_id, ws_inst = _folder_workspace_id_parts(binding['worktreeId'], binding['worktreePath'])
    if proj_id is None or ws_inst is None:
        return None
    if any(terminal.get(key) is not None and terminal.get(key) != ws_inst
           for key in ('worktreeInstanceId', 'instanceId', 'lineageWorktreeInstanceId')):
        return None
    if terminal.get('repoId') is not None and terminal.get('repoId') != proj_id:
        return None
    provider = _canonical_supported_agent(terminal.get('agentIdentity'))
    if provider is None:
        return None
    return {
        'binding': binding,
        'handle': binding['handle'],
        'incarnation_id': binding['incarnationId'],
        'tab_id': binding['tabId'],
        'leaf_id': binding['leafId'],
        'pane_key': pane_key,
        'worktree_path': binding['worktreePath'],
        'worktree_id': binding['worktreeId'],
        'workspace_selector': 'id:' + binding['worktreeId'],
        'project_id': proj_id,
        'workspace_instance_id': ws_inst,
        'provider': provider,
        'placement': [ws_inst, proj_id, binding['worktreeId']],
        'parent': 'folder:' + proj_id,
    }


def read_folder_analyst_seat(terminal, *, pod_state_home=None):
    """Read-only folder Analyst verification from terminal + launch record + persisted Pod binding.

    Does not read or trust Orca `worktree ps` rows. Returns ``(record, ident)`` only when the
    local terminal identity, validated `.analyst` launch record (parsed with bounded duplicate-key
    rejection), live process/boot/unique-pane check, deterministic `analyst_objective_id`, and
    persisted Pod `folder-<project uuid>` no-delivery binding all agree; else ``(None, None)``.
    """
    ident = folder_terminal_identity(terminal)
    if ident is None:
        return None, None
    binding = ident['binding']
    try:
        path = analyst_status_path(
            binding['worktreePath'], binding['handle'], workspace_id=binding['worktreeId'],
        )
        record = _read_folder_status_json(path)
        if _prove_folder_analyst_seat(record, ident, pod_state_home=pod_state_home) is not None:
            return record, ident
    except (OSError, ValueError, KeyError, TypeError, Refused, RecursionError):
        pass
    return None, None


def _prove_folder_analyst_seat(record, ident, *, pod_state_home=None):
    """Check a protected receipt against its exact pane, canonical topic and persisted Pod binding."""
    binding = ident['binding']
    route = record.get('route')
    projection = record.get('projection')
    process = record.get('process')
    if not isinstance(route, dict) or not isinstance(projection, dict):
        return None
    agent = _canonical_supported_agent(route.get('agent'))
    if agent is None or agent != ident['provider']:
        return None
    validated = _valid_folder_analyst_record(record, binding=binding)
    if validated is None:
        return None
    _, task_slug = validated
    if (record.get('analysts_project_id') != ident['project_id']
            or record.get('workspace_instance_id') != ident['workspace_instance_id']
            or record.get('workspace_id') != ident['worktree_id']
            or record.get('workspace_selector') != ident['workspace_selector']):
        return None
    expected_obj = analyst_objective_id(
        ident['worktree_path'], analyst_objective_binding(record, binding), record['run'],
        task=task_slug, workspace_id=ident['worktree_id'],
    )
    if record.get('objective') != expected_obj:
        return None
    if 'objective_delivery' in record and record.get('objective_delivery') != 'none':
        return None
    if record.get('dispatcher_role') not in ('director', 'lead'):
        return None
    if 'requested_route' in record:
        req_route = record.get('requested_route')
        if (not isinstance(req_route, dict)
                or _canonical_supported_agent(req_route.get('agent')) is None
                or not valid_analyst_route(req_route)):
            return None
    if not valid_analyst_route(route):
        return None
    if agent == 'claude':
        nonce = projection.get('status_nonce')
        project_valid = (
            set(projection) == {'status_task', 'status_nonce'}
            and projection.get('status_task') == task_slug
            and isinstance(nonce, str) and re.fullmatch(r'[0-9a-f]{32}', nonce) is not None
        )
    else:
        project_valid = projection == {}
    if not (
        record.get('role') == 'analyst'
        and valid_analyst_topic(record.get('topic'))
        and record.get('parent') == ident['parent']
        and record.get('placement') == ident['placement']
        and record.get('boot_id') == boot_id()
        and record.get('terminal') == binding
        and project_valid
        and _identity(process)
        and analyst_provider_matches(process, binding, agent, unique_pane=True)
    ):
        return None
    return _verify_persisted_folder_objective_binding(
        repository='folder-' + ident['project_id'],
        obj_id=expected_obj,
        worktree=ident['worktree_path'],
        run_id=record['run'],
        workspace_selector=ident['workspace_selector'],
        workspace_instance_id=ident['workspace_instance_id'],
        pod_state_home=pod_state_home,
        refusal_code='analyst_pod_open_failed',
    )


def read_folder_designer_seat(designer_terminal, analyst_terminal, *,
                              expected_repo, expected_task, expected_run, expected_run_generation):
    """Read-only same-folder Designer verification from terminal + own launch record + verified Analyst.

    Does not read or trust Orca `worktree ps` rows. Uses bounded duplicate-rejecting JSON parsing
    for the folder `.designer` receipt, requires distinct live panes in the exact same non-root
    folder workspace/instance, matching parent pane, repo/task, verified Run/generation, and
    `canonical_record` attestation when `source == 'legacy_bind'`.
    """
    d_ident = folder_terminal_identity(designer_terminal)
    a_ident = folder_terminal_identity(analyst_terminal)
    if d_ident is None or a_ident is None:
        return None, None
    if not _separate_live_panes(d_ident['binding'], a_ident['binding']):
        return None, None
    if (d_ident['worktree_id'] != a_ident['worktree_id']
            or d_ident['worktree_path'] != a_ident['worktree_path']
            or d_ident['project_id'] != a_ident['project_id']
            or d_ident['workspace_instance_id'] != a_ident['workspace_instance_id']):
        return None, None
    placement = [d_ident['workspace_instance_id'], a_ident['worktree_id'], d_ident['workspace_instance_id']]
    try:
        d_path = designer_status_path(
            d_ident['worktree_path'], d_ident['handle'], workspace_id=d_ident['worktree_id'],
        )
        rec = _read_folder_status_json(d_path)
        if not _validate_designer_record(rec):
            return None, None
        if (rec.get('parent_terminal') != a_ident['binding']
                or rec.get('placement') != placement
                or rec.get('terminal') != d_ident['binding']
                or rec.get('boot_id') != boot_id()):
            return None, None
    except (OSError, ValueError, KeyError, TypeError, Refused, RecursionError):
        return None, None
    if (rec.get('workspace_kind') != 'folder'
            or rec.get('topology') != 'same_folder'
            or rec.get('analysts_project_id') != a_ident['project_id']
            or rec.get('workspace_instance_id') != a_ident['workspace_instance_id']
            or rec.get('studied_repo') != expected_repo
            or rec.get('task_slug') != expected_task
            or (rec.get('parent_run'), rec.get('parent_run_generation')) != (expected_run, expected_run_generation)):
        return None, None
    if rec.get('source') == 'legacy_bind' and rec.get('analyst_attestation') != 'canonical_record':
        return None, None
    return rec, d_ident


def analyst_parent(dispatcher_role, worktree):
    """Legacy 2-argument read/bind compatibility helper for pre-migration worktree Analysts."""
    from om_roles_thin import placement

    if dispatcher_role == 'lead':
        project, _ = direct_worktree(worktree)
        return placement('lead', project)
    return placement('director')


def _is_registered_repo(project):
    import om_core as c

    try:
        repos = c.config().get('repos')
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return isinstance(repos, (dict, list, tuple, set, frozenset)) and project in repos


def _require_analyst_worktree(worktree):
    """Legacy read/bind pre-gate for pre-migration Git task worktrees only (never used for start)."""
    try:
        project, task = direct_worktree(worktree)
    except (OSError, ValueError, KeyError, TypeError):
        raise Refused('analyst_placement_unknown') from None
    if not _is_registered_repo(project):
        raise Refused('analyst_placement_unknown')
    return project, task


def _valid_project_id(value):
    return (isinstance(value, str) and 0 < len(value) <= 128 and value == value.strip()
            and value.isprintable() and '::' not in value and not any(ch.isspace() for ch in value))


def verify_analysts_project(native):
    """Discover the one permanent local Orca Analysts folder project strictly by exact root path."""
    root = _validate_analysts_root_dir()
    try:
        listed = _local_call(native, 'repo', 'list')
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        raise Refused('analyst_root_invalid') from None
    repos = listed.get('repos') if isinstance(listed, dict) else None
    if not isinstance(repos, list):
        raise Refused('analyst_root_invalid')
    matches = [row for row in repos if isinstance(row, dict) and row.get('path') == str(root)]
    if len(matches) != 1:
        raise Refused('analyst_root_invalid')
    row = matches[0]
    repo_id = row.get('id')
    if (row.get('kind') != 'folder' or not _valid_project_id(repo_id)
            or (row.get('hostId') is not None and row.get('hostId') != 'local')):
        raise Refused('analyst_root_invalid')
    return {'root': root, 'repo_id': repo_id, 'repo': row}


def verify_analysts_lab_root(native, analysts_info):
    """Verify the permanent local Analysts root workspace ('Lab') strictly by exact native ID and instance."""
    root_str = str(analysts_info['root'])
    expected_repo_id = analysts_info['repo_id']
    lab_raw_id = f'{expected_repo_id}::{root_str}'
    lab_selector = 'id:' + lab_raw_id
    try:
        shown = _local_call(native, 'worktree', 'show', '--worktree', lab_selector)
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        raise Refused('analyst_root_invalid') from None
    wt = shown.get('worktree') if isinstance(shown, dict) else None
    if not isinstance(wt, dict):
        raise Refused('analyst_root_invalid')
    if (wt.get('repoId') != expected_repo_id
            or wt.get('hostId') != 'local'
            or wt.get('path') != root_str
            or wt.get('isMainWorktree') is not True
            or wt.get('id') != lab_raw_id):
        raise Refused('analyst_root_invalid')
    if wt.get('branch') or wt.get('head'):
        raise Refused('analyst_root_invalid')
    if (wt.get('parentWorktreeId') is not None
            or wt.get('parentWorktreeInstanceId') is not None
            or wt.get('parent') is not None):
        raise Refused('analyst_root_invalid')
    inst = wt.get('instanceId')
    alt_inst = wt.get('worktreeInstanceId')
    if not _valid_instance_id(inst) or (alt_inst is not None and alt_inst != inst):
        raise Refused('analyst_root_invalid')
    addr = wt.get('address')
    if (not isinstance(addr, dict)
            or addr.get('environment') != 'local'
            or addr.get('worktree') != lab_selector):
        raise Refused('analyst_root_invalid')
    if addr.get('line') is not None and (not isinstance(addr['line'], str) or lab_selector not in addr['line']):
        raise Refused('analyst_root_invalid')
    return {'id': lab_raw_id, 'instance_id': inst, 'selector': lab_selector, 'worktree': wt}


def _is_local_environment_value(value):
    """Accept exact 'local' string or genuine Orca local environment mapping {'id': 'local', ...}."""
    if value == 'local':
        return True
    if not isinstance(value, dict) or value.get('id') != 'local':
        return False
    name = value.get('name')
    if name is not None and name != 'local':
        return False
    host_id = value.get('hostId')
    if host_id is not None and host_id != 'local':
        return False
    if value.get('isRemote') is True:
        return False
    return True


def _normalize_native_lineage(lineage):
    """Normalize Orca native `lineage` object to (child_id, child_inst, parent_id, parent_inst)."""
    if not isinstance(lineage, dict):
        raise Refused('analyst_workspace_invalid')
    child_id = lineage.get('worktreeId')
    child_inst = lineage.get('worktreeInstanceId')
    parent_id = lineage.get('parentWorktreeId')
    parent_inst = lineage.get('parentWorktreeInstanceId')
    if (not _valid_raw_workspace_id(child_id) or not _valid_instance_id(child_inst)
            or not _valid_raw_workspace_id(parent_id) or not _valid_instance_id(parent_inst)):
        raise Refused('analyst_workspace_invalid')
    return child_id, child_inst, parent_id, parent_inst


def _normalize_native_workspace_lineage(workspace_lineage):
    """Normalize Orca native `workspaceLineage` object to (child_id, child_inst, parent_id, parent_inst)."""
    if not isinstance(workspace_lineage, dict):
        raise Refused('analyst_workspace_invalid')
    child_key = workspace_lineage.get('childWorkspaceKey')
    child_inst = workspace_lineage.get('childInstanceId')
    parent_key = workspace_lineage.get('parentWorkspaceKey')
    parent_inst = workspace_lineage.get('parentInstanceId')
    if (not isinstance(child_key, str) or not child_key.startswith('worktree:')
            or not isinstance(parent_key, str) or not parent_key.startswith('worktree:')):
        raise Refused('analyst_workspace_invalid')
    child_id = child_key.removeprefix('worktree:')
    parent_id = parent_key.removeprefix('worktree:')
    if (not _valid_raw_workspace_id(child_id) or not _valid_instance_id(child_inst)
            or not _valid_raw_workspace_id(parent_id) or not _valid_instance_id(parent_inst)):
        raise Refused('analyst_workspace_invalid')
    return child_id, child_inst, parent_id, parent_inst


def _verify_lab_parent_metadata(wt, lab_info, *, root_str, expected_repo_id):
    """Check that optional flat and navigation metadata agrees with the verified local Lab."""
    lab_id = lab_info['id']
    lab_inst = lab_info['instance_id']
    lab_selector = lab_info['selector']
    p_env = wt.get('parentEnvironment')
    if p_env is not None and not _is_local_environment_value(p_env):
        raise Refused('analyst_workspace_invalid')
    p_host = wt.get('parentHostId')
    if p_host is not None and p_host != 'local':
        raise Refused('analyst_workspace_invalid')
    p_repo = wt.get('parentRepoId')
    if p_repo is not None and p_repo != expected_repo_id:
        raise Refused('analyst_workspace_invalid')
    p_path = wt.get('parentPath')
    if p_path is not None and p_path != root_str:
        raise Refused('analyst_workspace_invalid')

    p_id = wt.get('parentWorktreeId')
    p_inst = wt.get('parentWorktreeInstanceId')
    p_alt_inst = wt.get('parentInstanceId')
    if p_id is not None and p_id != lab_id:
        raise Refused('analyst_workspace_invalid')
    if p_inst is not None and p_inst != lab_inst:
        raise Refused('analyst_workspace_invalid')
    if p_alt_inst is not None:
        if p_inst is not None and p_alt_inst != p_inst:
            raise Refused('analyst_workspace_invalid')
        if p_alt_inst != lab_inst:
            raise Refused('analyst_workspace_invalid')

    parent_obj = wt.get('parent')
    if parent_obj is not None:
        if not isinstance(parent_obj, dict):
            raise Refused('analyst_workspace_invalid')
        p_state = parent_obj.get('state')
        if p_state is not None and p_state != 'known':
            raise Refused('analyst_workspace_invalid')
        if parent_obj.get('hostId') is not None and parent_obj.get('hostId') != 'local':
            raise Refused('analyst_workspace_invalid')
        if (parent_obj.get('environment') is not None
                and not _is_local_environment_value(parent_obj.get('environment'))):
            raise Refused('analyst_workspace_invalid')
        if parent_obj.get('repoId') is not None and parent_obj.get('repoId') != expected_repo_id:
            raise Refused('analyst_workspace_invalid')
        if parent_obj.get('path') is not None and parent_obj.get('path') != root_str:
            raise Refused('analyst_workspace_invalid')
        if parent_obj.get('isMainWorktree') is not None and parent_obj.get('isMainWorktree') is not True:
            raise Refused('analyst_workspace_invalid')
        if parent_obj.get('selector') is not None and parent_obj.get('selector') != lab_selector:
            raise Refused('analyst_workspace_invalid')
        p_addr = parent_obj.get('address')
        if p_addr is not None:
            if (not isinstance(p_addr, dict)
                    or p_addr.get('environment') != 'local'
                    or p_addr.get('worktree') != lab_selector):
                raise Refused('analyst_workspace_invalid')
            if (p_addr.get('line') is not None
                    and (not isinstance(p_addr['line'], str) or lab_selector not in p_addr['line'])):
                raise Refused('analyst_workspace_invalid')
        n_id = parent_obj.get('worktreeId')
        n_alt_id = parent_obj.get('id')
        if n_id is not None and n_alt_id is not None and n_id != n_alt_id:
            raise Refused('analyst_workspace_invalid')
        nested_id = n_id if n_id is not None else n_alt_id
        if nested_id is not None and nested_id != lab_id:
            raise Refused('analyst_workspace_invalid')
        n_inst = parent_obj.get('worktreeInstanceId')
        n_alt_inst = parent_obj.get('instanceId')
        if n_inst is not None and n_alt_inst is not None and n_inst != n_alt_inst:
            raise Refused('analyst_workspace_invalid')
        nested_inst = n_inst if n_inst is not None else n_alt_inst
        if nested_inst is not None and nested_inst != lab_inst:
            raise Refused('analyst_workspace_invalid')

    return any(
        value is not None
        for value in (p_id, p_inst, p_alt_inst, p_env, p_host, p_repo, p_path, parent_obj)
    )


def _verify_analyst_lab_parent(wt, lab_info, *, root_str, expected_repo_id,
                               child_id=None, child_instance_id=None, require_lab_parent=True):
    """Verify exact local Lab parent lineage on a non-root Analyst folder workspace.

    Requires authoritative Orca native `lineage` and `workspaceLineage` matching the current child
    raw ID/instance, verified local Lab raw ID/instance, exact project/root, and each other.
    Optional flat top-level parent fields only corroborate and never replace either native object.
    Treats navigation `parent` as display-only (never authoritative proof or name/path trust) while
    tolerating genuine local environment mappings and refusing missing, partial, stale,
    contradictory, remote, or foreign/root/sibling parent metadata.
    """
    child_raw_id = child_id if child_id is not None else wt.get('id')
    child_inst = child_instance_id if child_instance_id is not None else wt.get('instanceId')
    lab_id = lab_info['id']
    lab_inst = lab_info['instance_id']
    lab_selector = lab_info['selector']
    if (not _valid_raw_workspace_id(child_raw_id) or not _valid_instance_id(child_inst)
            or child_raw_id != _expected_folder_worktree_id(expected_repo_id, root_str, child_inst)
            or lab_id != f'{expected_repo_id}::{root_str}' or not _valid_instance_id(lab_inst)
            or lab_selector != 'id:' + lab_id or child_raw_id == lab_id):
        raise Refused('analyst_workspace_invalid')

    has_metadata = _verify_lab_parent_metadata(
        wt, lab_info, root_str=root_str, expected_repo_id=expected_repo_id,
    )
    raw_lineage = wt.get('lineage')
    raw_ws_lineage = wt.get('workspaceLineage')
    expected_tuple = (child_raw_id, child_inst, lab_id, lab_inst)
    has_native_lineage = False
    if raw_lineage is not None or raw_ws_lineage is not None:
        if raw_lineage is None or raw_ws_lineage is None:
            raise Refused('analyst_workspace_invalid')
        lin_tuple = _normalize_native_lineage(raw_lineage)
        ws_lin_tuple = _normalize_native_workspace_lineage(raw_ws_lineage)
        if lin_tuple != ws_lin_tuple or lin_tuple != expected_tuple:
            raise Refused('analyst_workspace_invalid')
        has_native_lineage = True

    if not has_native_lineage:
        if has_metadata or require_lab_parent:
            raise Refused(
                'analyst_workspace_invalid',
                detail=(
                    'Analyst workspace must be parented directly under the local Lab root workspace; '
                    'if unparented, link it via `orca worktree set --environment local '
                    '--worktree id:<RAW_WORKTREE_ID> --parent-worktree id:<LAB_ROOT_WORKTREE_ID> --json` '
                    'and confirm exact native Lab lineage in `orca worktree show`.'
                ),
            )
        return


def _analyst_lab_legacy_workspace(terminal, inventory, native):
    """Verify a legacy pre-migration Git worktree Analyst whose Orca parent was re-linked under Lab."""
    from om_orca_names import _rows

    try:
        analysts_info = verify_analysts_project(native)
        lab_info = verify_analysts_lab_root(native, analysts_info)
        raw_trees = _rows(inventory, 'worktrees')
    except (Refused, ValueError):
        return None, None, None
    child_id = terminal.get('worktreeId')
    child_path = terminal.get('worktreePath')
    if not isinstance(child_id, str) or not child_id or not isinstance(child_path, str) or not child_path:
        return None, None, None
    if (sum(isinstance(row, dict) and row.get('worktreeId') == child_id for row in raw_trees) != 1
            or sum(isinstance(row, dict) and row.get('path') == child_path for row in raw_trees) != 1):
        return None, None, None
    children = [
        row for row in raw_trees
        if isinstance(row, dict) and row.get('hostId') == 'local'
        and row.get('isMainWorktree') is False and row.get('worktreeId') == child_id
    ]
    if len(children) != 1:
        return None, None, None
    child, = children
    lab_id = lab_info['id']
    lab_inst = lab_info['instance_id']
    lab_rows = [row for row in raw_trees if isinstance(row, dict) and row.get('worktreeId') == lab_id]
    if lab_rows:
        if len(lab_rows) != 1:
            return None, None, None
        lab_row = lab_rows[0]
        if (lab_row.get('hostId') != 'local'
                or lab_row.get('isMainWorktree') is not True
                or lab_row.get('path') != str(analysts_info['root'])
                or lab_row.get('worktreeInstanceId') != lab_inst):
            return None, None, None
    child_inst = child.get('worktreeInstanceId')
    if (child.get('path') == child_path
            and isinstance(child_inst, str) and child_inst
            and child.get('parentWorktreeId') == lab_id
            and child.get('parentWorktreeInstanceId') == lab_inst):
        try:
            _verify_lab_parent_metadata(child, lab_info, root_str=str(analysts_info['root']),
                                        expected_repo_id=analysts_info['repo_id'])
            expected = (child_id, child_inst, lab_id, lab_inst)
            for key, normalize in (('lineage', _normalize_native_lineage),
                                   ('workspaceLineage', _normalize_native_workspace_lineage)):
                native_lineage = child.get(key)
                if native_lineage is not None and normalize(native_lineage) != expected:
                    return None, None, None
        except Refused:
            return None, None, None
        return child, [child_inst, lab_id, lab_inst], f"folder:{analysts_info['repo_id']}"
    return None, None, None


def analyst_folder_workspace(native, binding, analysts_info, *, repo=None, task=None,
                             require_repo_task=True, require_lab_parent=True,
                             allow_legacy_display=False):
    """Verify the seat's exact non-root native Orca folder workspace sharing Analysts ROOT.

    Refuses the Lab root/main workspace strictly by `isMainWorktree` and native ID
    (never by path, since every non-root sibling shares `path == ROOT`), refuses malformed or
    unbound `instanceId`, refuses Git branches/heads, verifies exact local Lab parent lineage
    (authoritative native `lineage` and `workspaceLineage` matching verified Lab root, with
    optional flat fields only corroborating, refusing missing/stale/ambiguous/unrelated/repo/
    Lead/Director parents), and validates task-only `<task-slug>` display against explicit
    validated launch inputs (accepting legacy `<repo> · <task-slug>` only when explicitly
    authorized against an already validated bound record, never inferring repo from displayName).
    """
    root_str = str(analysts_info['root'])
    expected_repo_id = analysts_info['repo_id']
    worktree_id = binding.get('worktreeId')
    worktree_path = binding.get('worktreePath')
    if not _valid_raw_workspace_id(worktree_id) or worktree_path != root_str:
        raise Refused('analyst_workspace_invalid')
    # Refuse the root workspace ID directly before querying (Lab has no ::workspace:<uuid>).
    if worktree_id == f'{expected_repo_id}::{root_str}':
        raise Refused(
            'analyst_workspace_invalid',
            detail=(
                'Lab is the root workspace and cannot be used as an Analyst seat; create a non-root '
                'workspace via `orca worktree create --environment local --name "<task-slug>" '
                f'--repo id:<project> --parent-worktree id:<project>::{root_str} --json`, '
                'inspect it via `orca worktree show --environment local --worktree id:<raw_id> --json` '
                '(if unparented, run `orca worktree set --environment local --worktree id:<raw_id> '
                f'--parent-worktree id:<project>::{root_str} --json` and show again), '
                'and launch only after exact native Lab lineage is confirmed.'
            ),
        )
    try:
        shown = _local_call(native, 'worktree', 'show', '--worktree', 'id:' + worktree_id)
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        raise Refused('analyst_workspace_invalid') from None
    wt = shown.get('worktree') if isinstance(shown, dict) else None
    if not isinstance(wt, dict):
        raise Refused('analyst_workspace_invalid')
    if wt.get('repoId') != expected_repo_id:
        raise Refused('analyst_root_invalid')
    if (wt.get('hostId') != 'local'
            or wt.get('path') != root_str
            or wt.get('isMainWorktree') is not False):
        raise Refused('analyst_workspace_invalid')
    if wt.get('branch') or wt.get('head'):
        raise Refused('analyst_workspace_invalid')
    inst = wt.get('instanceId')
    alt_inst = wt.get('worktreeInstanceId')
    if not _valid_instance_id(inst) or (alt_inst is not None and alt_inst != inst):
        raise Refused('analyst_workspace_invalid')
    expected_raw_id = _expected_folder_worktree_id(expected_repo_id, root_str, inst)
    if wt.get('id') != expected_raw_id or worktree_id != expected_raw_id:
        raise Refused('analyst_workspace_invalid')
    expected_selector = 'id:' + expected_raw_id
    addr = wt.get('address')
    if (not isinstance(addr, dict)
            or addr.get('environment') != 'local'
            or addr.get('worktree') != expected_selector):
        raise Refused('analyst_workspace_invalid')
    if addr.get('line') is not None and (not isinstance(addr['line'], str) or expected_selector not in addr['line']):
        raise Refused('analyst_workspace_invalid')

    lab_info = analysts_info.get('lab') or verify_analysts_lab_root(native, analysts_info)
    if isinstance(analysts_info, dict) and 'lab' not in analysts_info:
        analysts_info['lab'] = lab_info
    _verify_analyst_lab_parent(
        wt, lab_info, root_str=root_str, expected_repo_id=expected_repo_id,
        child_id=expected_raw_id, child_instance_id=inst,
        require_lab_parent=require_lab_parent,
    )

    raw_display = wt.get('displayName')
    if (not isinstance(raw_display, str) or not raw_display
            or raw_display != raw_display.strip()
            or raw_display == ANALYSTS_ROOT_WORKSPACE_NAME):
        raise Refused(
            'analyst_workspace_invalid',
            detail='Pre-register the Analyst workspace displayName to exact `<task-slug>` before launching.',
        )

    if repo is not None or task is not None:
        val_repo, val_task = _validate_repo_and_task(repo, task)
        if not _analyst_folder_display_matches(
            raw_display, val_repo, val_task, allow_legacy_composite=allow_legacy_display,
        ):
            raise Refused(
                'analyst_workspace_invalid',
                detail=(
                    'Analyst workspace displayName must match exact validated `<task-slug>` '
                    '(legacy `<repo> · <task-slug>` is accepted only against an already validated bound record).'
                ),
            )
        validate_optional_analyst_notes_dir(val_repo, val_task)
        topic = analyst_folder_display(val_repo, val_task)
        return wt, [inst, expected_repo_id, expected_raw_id], topic, expected_selector, inst, val_repo, val_task

    if require_repo_task:
        raise Refused(
            'analyst_workspace_invalid',
            detail='Explicit validated `--repo` and `--task` are required for native Lab Analyst launch/relaunch.',
        )
    return wt, [inst, expected_repo_id, expected_raw_id], None, expected_selector, inst, None, None


def analyst_folder_placement(native, binding, *, repo=None, task=None,
                             require_repo_task=True, allow_legacy_display=False):
    """Validate Analysts root, discovered Orca folder project, Lab root, and exact non-root shared-ROOT seat."""
    _require_analyst_folder(binding['worktreePath'], repo=repo, task=task)
    analysts_info = dict(verify_analysts_project(native))
    wt, placement, topic, selector, inst, resolved_repo, resolved_task = analyst_folder_workspace(
        native, binding, analysts_info, repo=repo, task=task,
        require_repo_task=require_repo_task, allow_legacy_display=allow_legacy_display,
    )
    lab_info = analysts_info['lab']
    return {
        'project': resolved_repo,
        'task': resolved_task,
        'analysts_root': str(analysts_info['root']),
        'analysts_project_id': analysts_info['repo_id'],
        'lab_workspace_id': lab_info['id'],
        'lab_instance_id': lab_info['instance_id'],
        'workspace': wt,
        'workspace_id': wt['id'],
        'workspace_instance_id': inst,
        'workspace_selector': selector,
        'placement': placement,
        'topic': topic,
    }


def require_pod_folder_support(worktree, *, pod_runner=None):
    """Gate before side effects on Pod's read-only literal capabilities.folder_no_delivery=true marker."""
    runner = _run_pod if pod_runner is None else pod_runner
    try:
        cfg = runner(['config', '--json'], cwd=worktree)
    except (OSError, ValueError, Refused, subprocess.TimeoutExpired):
        raise Refused('pod_folder_support_missing') from None
    if not isinstance(cfg, dict) or _has_nonfinite_float(cfg):
        raise Refused('pod_folder_support_missing')
    caps = cfg.get('capabilities')
    if not isinstance(caps, dict) or caps.get('folder_no_delivery') is not True:
        raise Refused('pod_folder_support_missing')
    return cfg


def _local_call(native, *argv, timeout=None):
    """Invoke native Orca CLI pinned to the exact local runtime (`--environment local` + sanitized env)."""
    from om_orca_names import _call_local, orca

    return _call_local(native or orca, argv, timeout=timeout)


def _startup_shell_process(terminal, pid, *, owner_uid=None):
    """Check Orca's PTY root PID against the kernel and its inherited pane identity."""
    import pwd

    owner_uid = os.getuid() if owner_uid is None else owner_uid
    shell = pathlib.Path(pwd.getpwuid(owner_uid).pw_shell).resolve(strict=True)
    proc = PROC / str(pid)
    process = _validated_live_stat(PROC, pid, owner_uid)
    if ((proc / 'exe').resolve(strict=True) != shell or not analyst_pane_matches(proc, terminal, unique=True)
            or os.readlink(proc / 'cwd') != terminal['worktreePath']
            or process['state'] != 'S' or not process['tty_nr']
            or pid != process['session'] or pid != process['pgrp'] or process['pgrp'] != process['tpgid']
            or (proc / 'task' / str(pid) / 'children').read_bytes().strip()):
        return None
    return _stable_stat_identity(process)


def _startup_pty_root(native, terminal):
    census = _local_call(native, 'diagnostics', 'memory', timeout=8)
    key = terminal['tabId'] + ':' + terminal['leafId']
    matches = [session['pid'] for worktree in census['worktrees'] if worktree['worktreeId'] == terminal['worktreeId']
               for session in worktree['sessions']
               if session['sessionId'] == terminal['ptyId'] and session['paneKey'] == key]
    if len(matches) != 1 or type(matches[0]) is not int or matches[0] < 2:
        raise Refused('startup_pty_root_unproved')
    return matches[0]


def _pristine_shell_prompt(native, terminal):
    """Require the stock Lab prompt and zero completed output lines in Orca's retained stream."""
    import om_core as c

    handle = terminal['handle']
    prefix = ('terminal', 'read', '--terminal', handle)
    stream = _local_call(native, *prefix, '--limit', '2', '--cursor', '0', timeout=5)['terminal']
    screen = _local_call(native, *prefix, '--limit', '8', '--screen', timeout=5)['terminal']
    if not all(row.get('handle') == handle and row.get('status') == 'running'
               and row.get('truncated') is False and row.get('limited') is False
               and row.get('latestCursor') == '0' and not row.get('draft')
               for row in (screen, stream)):
        return False
    if stream.get('source') != 'stream' or stream.get('tail') != [] or screen.get('source') != 'screen':
        return False
    prompt = '~/' + pathlib.Path(terminal['worktreePath']).relative_to(c.HOME).as_posix()
    lines = screen.get('tail')
    if not isinstance(lines, list) or not all(isinstance(line, str) for line in lines):
        return False
    visible = [line.strip() for line in lines]

    def stock(line):
        return line.endswith('') and line[:-1].rstrip() == prompt

    # Orca's zsh renderer can retain two stock prompts around zsh's partial-line marker.
    return ((len(visible) == 1 and stock(visible[0]))
            or (len(visible) == 3 and stock(visible[0]) and visible[1] == '%' and stock(visible[2])))


def _single_startup_pane(native, terminal, *, exclusive=False):
    from om_orca_names import _rows

    view = _local_call(native, 'terminal', 'list', '--worktree', 'id:' + terminal['worktreeId'],
                       '--limit', '32', '--include-visual-layouts', timeout=5)
    rows = _rows(view, 'terminals')
    if exclusive and len(rows) != 1:
        return False
    matching_tab = [row for row in rows if row.get('tabId') == terminal['tabId']]
    if (len(matching_tab) != 1 or any(matching_tab[0].get(key) != terminal[key]
                                     for key in ('handle', 'incarnationId', 'worktreeId', 'worktreePath',
                                                 'tabId', 'leafId', 'ptyId', 'lastOutputAt'))):
        return False
    layouts = view['visualLayouts']
    if (len(layouts) != 1 or layouts[0]['worktreeId'] != terminal['worktreeId']
            or layouts[0]['worktreePath'] != terminal['worktreePath']):
        return False
    root = layouts[0]['root']
    if root['type'] != 'group':
        return False
    tabs = [tab for tab in root['tabs'] if tab['tabId'] == terminal['tabId']]
    if len(tabs) != 1 or (exclusive and len(root['tabs']) != 1):
        return False
    pane = tabs[0]['panes']
    return (pane['type'] == 'terminal' and pane['connected'] is True
            and all(pane[key] == terminal[key] for key in ('handle', 'tabId', 'leafId')))


def _startup_shell_snapshot(native, handle, workspace):
    if handle is None:
        return None, None
    try:
        if not isinstance(handle, str) or not HANDLE.fullmatch(handle):
            raise Refused('startup_terminal_unproved')
        term = _local_call(native, 'terminal', 'show', '--terminal', handle, timeout=5).get('terminal')
        if not isinstance(term, dict):
            raise Refused('startup_terminal_unproved')
        binding = analyst_terminal_binding(term)
        if (binding['handle'] != handle or binding['worktreeId'] != workspace['id']
                or binding['worktreePath'] != workspace['path'] or term.get('agentIdentity')
                or not term.get('ptyId') or type(term.get('lastOutputAt')) is not int):
            raise Refused('startup_terminal_unproved')
        if not _pristine_shell_prompt(native, binding):
            raise Refused('startup_prompt_unproved')
        process = _startup_shell_process(binding, _startup_pty_root(native, term))
        if process is None:
            raise Refused('startup_process_unproved')
        if not _single_startup_pane(native, term):
            raise Refused('startup_single_pane_unproved')
        return (binding, term['ptyId'], term['lastOutputAt'], process), None
    except Refused as exc:
        return None, exc.code
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return None, 'startup_shell_evidence_unavailable'


def _discover_startup_shell(native, workspace):
    """Only a sole terminal in the workspace before launch can be its initial shell."""
    from om_orca_names import _rows

    try:
        rows = _rows(_local_call(native, 'terminal', 'list', '--worktree', 'id:' + workspace['id'],
                                 '--limit', '32', timeout=5), 'terminals')
        if not rows:
            return None, None
        if len(rows) == 1:
            return _startup_shell_snapshot(native, rows[0]['handle'], workspace)
        return None, 'startup_terminal_ambiguous'
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return None, 'startup_shell_evidence_unavailable'


def _close_startup_shell(native, check, workspace, *seats):
    """Close just the attested pane after both the seat and the original shell are rechecked."""
    snapshot, reason = check
    if snapshot is None:
        return False, reason
    shell = snapshot[0]
    if any(shell['handle'] == seat['handle'] or shell['tabId'] == seat['tabId'] for seat in seats):
        return False, 'startup_tab_contains_seat'
    current, reason = _startup_shell_snapshot(native, shell['handle'], workspace)
    if current != snapshot:
        return False, reason or 'startup_terminal_changed'
    try:
        closed = _local_call(native, 'terminal', 'close', '--terminal', shell['handle'], timeout=5)['close']
        if closed['handle'] != shell['handle']:
            return False, 'startup_close_unconfirmed'
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return False, 'startup_close_unconfirmed'
    return True, None


def _read_standing_roles(project):
    """Read root-owned standing role records for one registered project via om_cleanup_state."""
    import om_core as c

    try:
        proc = subprocess.run(
            ['sudo', '-n', '/usr/bin/python3', '-I',
             str(c.INSTALLED / 'lib/om_cleanup_state.py'), 'presentation', project],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode != 0:
            raise Refused('analyst_placement_unknown')
        data = json.loads(proc.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise Refused('analyst_placement_unknown') from None
    records = data.get('records') if isinstance(data, dict) else None
    if not isinstance(records, list):
        raise Refused('analyst_placement_unknown')
    return [row for row in records if isinstance(row, dict)]


def _verify_standing_parent(parent, native, parent_worktree_id, *, standing_reader=None):
    """Prove the expected Lead/Director is a protected live standing role whose terminal matches the parent worktree."""
    reader = standing_reader or _read_standing_roles
    try:
        rows = reader(parent['project'])
    except Refused:
        raise
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        raise Refused('analyst_placement_unknown') from None
    if not isinstance(rows, list):
        raise Refused('analyst_placement_unknown')
    matches = [
        row for row in rows
        if isinstance(row, dict)
        and row.get('role') == parent['role']
        and row.get('project') == parent['project']
        and row.get('worktree') == parent['worktree']
        and row.get('state') == 'running'
        and isinstance(row.get('terminal'), str)
        and HANDLE.fullmatch(row['terminal'])
    ]
    if len(matches) != 1:
        raise Refused('analyst_placement_unknown')
    term_handle = matches[0]['terminal']
    try:
        shown = _local_call(native, 'terminal', 'show', '--terminal', term_handle)
        term = shown.get('terminal') if isinstance(shown, dict) else None
        if not isinstance(term, dict):
            raise Refused('analyst_placement_unknown')
        parent_binding = analyst_terminal_binding(term)
    except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
        raise Refused('analyst_placement_unknown') from None
    if (parent_binding['handle'] != term_handle
            or parent_binding['worktreePath'] != parent['worktree']
            or parent_binding['worktreeId'] != parent_worktree_id):
        raise Refused('analyst_placement_unknown')
    return matches[0]


def _decode_strict_pod_utf8(raw, *, limit):
    """Require bounded strict UTF-8 Pod JSON output (rejecting UTF-16/UTF-32/UTF-8 BOMs and invalid UTF-8)."""
    if isinstance(raw, bytes):
        if len(raw) > limit or raw.startswith(b'\xef\xbb\xbf'):
            raise ValueError('Pod output exceeds read bound or carries a BOM.')
        return raw.decode('utf-8', errors='strict')
    if isinstance(raw, str):
        try:
            encoded = raw.encode('utf-8', errors='strict')
        except UnicodeEncodeError:
            raise ValueError('Pod output is not valid UTF-8.') from None
        if len(encoded) > limit or raw.startswith('\ufeff'):
            raise ValueError('Pod output exceeds read bound or carries a BOM.')
        return raw
    raise ValueError('Pod output is missing.')


def _has_nonfinite_float(value):
    """Return True if parsed JSON contains nonstandard NaN/Infinity/-Infinity floats anywhere."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, float) and not math.isfinite(item):
            return True
        if isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, (list, tuple)):
            stack.extend(item)
    return False


def _parse_pod_json_object(raw):
    """Parse a bounded strict UTF-8 Pod JSON object via om_pod_reads, rejecting BOMs, duplicates, and NaN/Infinity."""
    import om_pod_reads

    text = _decode_strict_pod_utf8(raw, limit=om_pod_reads.LIMIT)
    reply = om_pod_reads.loads(text, parse_int=om_pod_reads._bounded_int)
    if not isinstance(reply, dict) or _has_nonfinite_float(reply):
        raise ValueError('Pod output must be a JSON object with finite numbers.')
    return reply


def _run_pod_raw(args, *, cwd, stdin=None, timeout=180):
    """Run installed Pod CLI with local-only Orca env and return (returncode, raw_stdout_bytes)."""
    import om_core as c
    from om_orca_names import local_orca_env

    raw_stdin = stdin.encode('utf-8') if isinstance(stdin, str) else stdin
    try:
        proc = subprocess.run(
            [c.pod_bin(), *args],
            cwd=str(cwd),
            input=raw_stdin,
            env=local_orca_env(),
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        c.note_unanswered(f'pod {args[0]}')
        raise
    stdout = proc.stdout
    if isinstance(stdout, bytes):
        raw_bytes = stdout
    elif isinstance(stdout, str):
        raw_bytes = stdout.encode('utf-8')
    else:
        raw_bytes = None
    return proc.returncode, raw_bytes


_SAFE_POD_REFUSAL_CODES = frozenset({
    'worker_cap', 'no_eligible_route', 'route_not_pinned',
    'pinned_agent_excluded', 'route_outside_profiles', 'exclude_agent_implement',
    'objective_closed', 'objective_unknown', 'not_current_owner', 'dispatch_incomplete',
})


def _pod_refusal_detail(reply):
    """Format safe typed Pod `error` or `refused` codes without leaking raw provider or free-form hold text."""
    if not isinstance(reply, dict):
        return None
    err = reply.get('error') if isinstance(reply.get('error'), dict) else (
        reply.get('refused') if isinstance(reply.get('refused'), dict) else {}
    )
    code = err.get('code') if isinstance(err.get('code'), str) else None
    if code == 'role_held':
        return 'role_held — inspect `pod models status` before retrying.'
    if code not in _SAFE_POD_REFUSAL_CODES:
        if code and PROFILE_NAME.fullmatch(code):
            return f'{code} — inspect `pod status --json` before retrying.'
        return None
    fix = err.get('fix') if isinstance(err.get('fix'), str) else None
    msg = err.get('message') if isinstance(err.get('message'), str) else None
    parts = [p for p in (code, msg, ('Fix: ' + fix) if fix else None) if p]
    return ' — '.join(parts) if parts else None


def _run_pod(args, *, cwd, stdin=None, timeout=180):
    """Run installed Pod CLI with --json and local-only Orca env, strictly parsing UTF-8 JSON via om_pod_reads."""
    from om_pod_reads import valid_status_decisions

    rc, raw_bytes = _run_pod_raw(args, cwd=cwd, stdin=stdin, timeout=timeout)
    try:
        reply = _parse_pod_json_object(raw_bytes)
    except (ValueError, RecursionError):
        raise Refused('pod_command_failed') from None
    if rc != 0 or reply.get('status') == 'blocked':
        raise Refused('pod_command_failed', detail=_pod_refusal_detail(reply))
    if args and args[0] == 'status' and '--all' not in args and not valid_status_decisions(reply):
        raise Refused('pod_command_failed', detail='Pod objective status contains malformed decision fields.')
    return reply


def ensure_analyst_run(native, binding, topic, *, expected=None):
    """Bind to the seat's own exact local native Run using genuine session context (no raw `--from`)."""
    handle = binding['handle']
    try:
        current = _local_call(native, 'orchestration', 'run-current', '--full')
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        raise Refused('analyst_run_unknown') from None
    if not isinstance(current, dict) or 'run' not in current:
        raise Refused('analyst_run_unknown')
    row = current['run']
    if row is not None:
        if not isinstance(row, dict):
            raise Refused('analyst_run_unknown')
        bound = analyst_run_binding(row, handle, topic)
        if bound is None:
            raise Refused('analyst_run_foreign' if row.get('id') else 'analyst_run_unknown')
        if expected is not None and bound != expected:
            raise Refused('analyst_run_foreign')
        return bound
    if expected is not None:
        raise Refused('analyst_run_unknown', detail='The previously bound Analyst Run is no longer available.')

    retry_request = str(uuid.uuid5(
        uuid.NAMESPACE_URL,
        f"ce-analyst-run:{handle}:{binding['incarnationId']}:{binding['worktreePath']}:{topic}",
    ))
    create_argv = (
        'orchestration', 'run-create',
        '--objective', ANALYST_LABEL + topic,
        '--retry-request', retry_request,
        '--full',
    )
    try:
        created = _local_call(native, *create_argv)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        # Lost receipt: inspect run-current first; only replay same deterministic retry_request on explicit {'run': None}.
        try:
            check = _local_call(native, 'orchestration', 'run-current', '--full')
        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
            raise Refused('analyst_run_unknown') from None
        if not isinstance(check, dict) or 'run' not in check:
            raise Refused('analyst_run_unknown')
        check_row = check['run']
        if check_row is not None:
            if not isinstance(check_row, dict):
                raise Refused('analyst_run_unknown')
            bound = analyst_run_binding(check_row, handle, topic)
            if bound is None:
                raise Refused('analyst_run_foreign' if check_row.get('id') else 'analyst_run_unknown')
            return bound
        try:
            created = _local_call(native, *create_argv)
        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
            raise Refused('analyst_run_unknown') from None
    except (KeyError, TypeError):
        raise Refused('analyst_run_unknown') from None

    if not isinstance(created, dict) or not isinstance(created.get('run'), dict):
        raise Refused('analyst_run_unknown')
    bound = analyst_run_binding(created['run'], handle, topic)
    if bound is None:
        raise Refused('analyst_run_unknown')
    return bound


def analyst_objective_binding(record, binding):
    """Return the original terminal binding used to derive a folder Analyst's Pod objective ID."""
    origin = record.get('origin_terminal') if isinstance(record, dict) else None
    if isinstance(origin, dict) and 'handle' in origin and 'incarnationId' in origin:
        return origin
    return binding


def analyst_objective_id(worktree, binding, run_id, *, task=None, workspace_id=None):
    """Derive a deterministic seat-exclusive Pod objective ID tied to this exact seat and Run."""
    if task is None:
        _, task = direct_worktree(worktree)
    ws_part = workspace_id if workspace_id is not None else str(worktree)
    digest = hashlib.sha256(
        f"ce-analyst-objective:{binding['handle']}:{binding['incarnationId']}:{run_id}:{ws_part}".encode()
    ).hexdigest()[:10]
    slug = re.sub(r'[^a-z0-9-]+', '-', task.lower()).strip('-')[:24] or 'seat'
    return f'analyst-{slug}-{digest}'


def _list_pod_objectives(worktree, pod_runner, *, timeout=180):
    """Read authoritative open Pod objectives via `pod status --all --json` parsed strictly from UTF-8 raw bytes."""
    import om_pod_reads

    if pod_runner is _run_pod:
        try:
            rc, raw_bytes = _run_pod_raw(['status', '--all', '--json'], cwd=worktree, timeout=timeout)
            text = _decode_strict_pod_utf8(raw_bytes, limit=om_pod_reads.LIMIT)
            if rc == 0:
                _parse_pod_json_object(text)
        except (OSError, ValueError, Refused, RecursionError, subprocess.TimeoutExpired):
            raise Refused('analyst_pod_open_failed') from None
        try:
            return om_pod_reads.objectives(rc, text)
        except (om_pod_reads.Problem, TypeError, ValueError):
            raise Refused('analyst_pod_open_failed') from None

    try:
        listed = pod_runner(['status', '--all', '--json'], cwd=worktree)
    except (OSError, ValueError, Refused, subprocess.TimeoutExpired):
        raise Refused('analyst_pod_open_failed') from None
    if isinstance(listed, (bytes, str)):
        try:
            raw_out = _decode_strict_pod_utf8(listed, limit=om_pod_reads.LIMIT)
            _parse_pod_json_object(raw_out)
        except (ValueError, RecursionError):
            raise Refused('analyst_pod_open_failed') from None
    elif isinstance(listed, dict):
        try:
            raw_out = json.dumps(listed, allow_nan=False)
        except (TypeError, ValueError):
            raise Refused('analyst_pod_open_failed') from None
    else:
        raise Refused('analyst_pod_open_failed')
    try:
        return om_pod_reads.objectives(0, raw_out)
    except (om_pod_reads.Problem, TypeError, ValueError):
        raise Refused('analyst_pod_open_failed') from None


def _verify_pod_no_delivery_proof(row, *, worktree, run_id, state_home=None):
    """Legacy Git-worktree objective JSONL proof reader (used only when workspace_selector is omitted)."""
    import om_pod_reads

    try:
        return om_pod_reads.read_objective_delivery_proof(
            row.repository,
            row.objective,
            expected_worktree=str(worktree),
            expected_run=run_id,
            state_home=state_home,
        )
    except om_pod_reads.Problem as exc:
        raise Refused(
            'analyst_pod_open_failed',
            detail=f"Pod objective {row.objective} failed authoritative no-delivery proof ({exc.code}).",
        ) from None


def _verify_pod_folder_objective(detail, *, obj_id, worktree, run_id, workspace_selector,
                                 workspace_instance_id, states=('open',)):
    """Validate Pod's native folder no-delivery objective payload from `open` or `status --objective`.

    Pod PR 352 / 0.23.8 reports:
      workspace_id = canonical address.worktree selector (`id:...`, not raw worktree.id)
      workspace_instance_id = native instanceId
      workspace_kind = 'folder', worktree = ROOT, exact own run, delivery = 'none',
      branch/target/pr explicitly present with value null.
    """
    if (not isinstance(detail, dict)
            or detail.get('objective') != obj_id
            or detail.get('state') not in states
            or detail.get('run') != run_id
            or detail.get('worktree') != str(worktree)
            or detail.get('workspace_id') != workspace_selector
            or detail.get('workspace_instance_id') != workspace_instance_id
            or detail.get('workspace_kind') != 'folder'
            or detail.get('delivery') != 'none'
            or 'branch' not in detail or detail['branch'] is not None
            or 'pr' not in detail or detail['pr'] is not None
            or 'target' not in detail or detail['target'] is not None):
        raise Refused(
            'analyst_pod_open_failed',
            detail=(f"Pod objective {obj_id} did not prove exact native folder no-delivery binding "
                    f"(worktree=ROOT, workspace_id={workspace_selector!r}, "
                    f"workspace_instance_id={workspace_instance_id!r}, workspace_kind='folder', "
                    f"delivery='none', explicit null branch/target/pr)."),
        )
    return detail


def _require_open_analyst_objective(obj_id, state):
    if state in ('closed', 'dropped'):
        raise Refused('analyst_pod_objective_closed',
                      detail=f"This seat's objective {obj_id} is {state}. A fresh Analyst seat is needed.")
    if state != 'open':
        raise Refused('analyst_pod_open_failed')


def _verify_open_analyst_objective(detail, worktree, obj_id, run_id, fp):
    _verify_pod_folder_objective(
        detail, obj_id=obj_id, worktree=worktree, run_id=run_id,
        workspace_selector=fp['workspace_selector'], workspace_instance_id=fp['workspace_instance_id'],
        states=('open', 'closed', 'dropped'),
    )
    _require_open_analyst_objective(obj_id, detail['state'])


def _refuse_missing_analyst_objective(worktree, obj_id, run_id, fp, pod_runner, *,
                                      director_bind=False, pod_state_home=None):
    workspace = {
        'workspace_selector': fp['workspace_selector'],
        'workspace_instance_id': fp['workspace_instance_id'],
    }
    try:
        detail = pod_runner(['status', '--objective', obj_id, '--json'], cwd=worktree)
    except Refused as exc:
        if (not director_bind or exc.detail is None
                or exc.detail.split(' — ', 1)[0] != 'folder_binding_mismatch'):
            raise Refused('analyst_pod_open_failed') from None
        # Pod refuses a Director's scoped read while the Analyst's workspace still exists.
        detail = _verify_persisted_folder_objective_binding(
            repository=f"folder-{fp['analysts_project_id']}", obj_id=obj_id,
            worktree=str(worktree), run_id=run_id, pod_state_home=pod_state_home,
            include_ended=True, **workspace,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise Refused('analyst_pod_open_failed') from None
    else:
        _verify_pod_folder_objective(
            detail, obj_id=obj_id, worktree=str(worktree), run_id=run_id,
            states=('closed', 'dropped'), **workspace,
        )
    _require_open_analyst_objective(obj_id, detail.get('state'))
    raise Refused('analyst_pod_open_failed')


def _valid_objective_id(value):
    return (isinstance(value, str) and 0 < len(value) <= 120
            and value == value.strip() and value.isprintable()
            and not any(ch.isspace() for ch in value))


def _valid_folder_analyst_record(record, *, binding=None, fp=None):
    """Validate canonical folder Analyst launch record fields (Run+gen, objective, registered repo, exact evidence_dir)."""
    from om_roles_thin import RUN

    if not isinstance(record, dict) or record.get('role') != 'analyst' or record.get('workspace_kind') != 'folder':
        return None
    proj_id = record.get('analysts_project_id')
    ws_inst = record.get('workspace_instance_id')
    studied_repo = record.get('studied_repo')
    task_slug = record.get('task_slug')
    if not _valid_project_id(proj_id) or not _valid_instance_id(ws_inst):
        return None
    try:
        val_repo, val_task = _validate_repo_and_task(studied_repo, task_slug)
    except Refused:
        return None
    if record.get('topic') != analyst_folder_display(val_repo, val_task):
        return None
    if binding is not None:
        worktree_path = binding['worktreePath']
    elif isinstance(record.get('terminal'), dict) and isinstance(record['terminal'].get('worktreePath'), str):
        worktree_path = record['terminal']['worktreePath']
    else:
        worktree_path = str(analysts_root())
    expected_raw_id = _expected_folder_worktree_id(proj_id, worktree_path, ws_inst)
    if (record.get('workspace_id') != expected_raw_id
            or record.get('workspace_selector') != 'id:' + expected_raw_id
            or record.get('parent') != 'folder:' + proj_id
            or record.get('placement') != [ws_inst, proj_id, expected_raw_id]):
        return None
    if binding is not None and binding['worktreeId'] != expected_raw_id:
        return None
    rec_run = record.get('run')
    rec_gen = record.get('run_generation')
    if not isinstance(rec_run, str) or not RUN.fullmatch(rec_run) or type(rec_gen) is not int or rec_gen <= 0:
        return None
    if not _valid_objective_id(record.get('objective')):
        return None
    if 'origin_terminal' in record:
        origin = record.get('origin_terminal')
        if (not isinstance(origin, dict) or set(origin) != {'handle', 'incarnationId'}
                or not isinstance(origin.get('handle'), str) or not HANDLE.fullmatch(origin['handle'])
                or not _valid_clean_terminal_token(origin.get('incarnationId'))):
            return None
    if 'provider_session' in record and record['provider_session'] is not None:
        from om_roles_thin import SESSION
        ps = record['provider_session']
        if not isinstance(ps, str) or not SESSION.fullmatch(ps):
            return None
        proj = record.get('projection')
        nonce = proj.get('status_nonce') if isinstance(proj, dict) else None
        if isinstance(nonce, str) and re.fullmatch(r'[0-9a-f]{32}', nonce) and ps.replace('-', '') != nonce:
            return None
    expected_ev = f'analysts/{val_task}'
    if record.get('evidence_dir') != expected_ev:
        return None
    try:
        analyst_evidence_path(worktree_path, expected_ev, project=val_repo)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if fp is not None:
        if (proj_id != fp['analysts_project_id']
                or expected_raw_id != fp['workspace_id']
                or ws_inst != fp['workspace_instance_id']
                or record.get('workspace_selector') != fp['workspace_selector']
                or (fp.get('project') is not None and val_repo != fp['project'])
                or (fp.get('task') is not None and val_task != fp['task'])
                or (fp.get('topic') is not None and record.get('topic') != fp['topic'])
                or record.get('placement') != fp['placement']):
            return None
    return val_repo, val_task


def _verify_persisted_folder_objective_binding(*, repository, obj_id, worktree, run_id,
                                               workspace_selector, workspace_instance_id,
                                               assignment=None, pod_state_home=None,
                                               include_ended=False,
                                               refusal_code='analyst_pod_open_failed'):
    """Attest exact folder namespace, workspace/instance, objective, Run, and persisted delivery=none via JSONL log."""
    import om_core as c
    import om_pod_reads

    reader = getattr(om_pod_reads, 'read_folder_objective_binding', None)
    if not callable(reader):
        raise Refused(
            refusal_code,
            detail=(f"Could not verify persisted Pod folder binding for objective {obj_id}; "
                    f"om_pod_reads.read_folder_objective_binding is unavailable."),
        )
    read_kwargs = {
        'expected_worktree': str(worktree),
        'expected_run': run_id,
        'state_home': pod_state_home,
        'home': c.HOME,
    }
    if assignment is not None:
        read_kwargs['assignment'] = assignment
    if include_ended:
        read_kwargs['include_ended'] = True
    try:
        persisted = reader(repository, obj_id, **read_kwargs)
    except (om_pod_reads.Problem, OSError, ValueError, TypeError) as exc:
        code = getattr(exc, 'code', None)
        suffix = f' ({code})' if isinstance(code, str) and code else ''
        raise Refused(
            refusal_code,
            detail=(f"Pod folder objective {obj_id} failed authoritative persisted no-delivery/binding proof"
                    f"{suffix}; refusing reuse/write/dispatch."),
        ) from None
    if (not isinstance(persisted, dict)
            or persisted.get('objective') != obj_id
            or persisted.get('run') != run_id
            or persisted.get('workspace_kind') != 'folder'
            or persisted.get('workspace_id') != workspace_selector
            or persisted.get('workspace_instance_id') != workspace_instance_id):
        raise Refused(
            refusal_code,
            detail=(f"Pod folder objective {obj_id} persisted binding does not match exact folder workspace "
                    f"({workspace_selector!r}, {workspace_instance_id!r}, run={run_id!r}); refusing."),
        )
    if assignment is not None:
        asg = persisted.get('assignment')
        if not isinstance(asg, dict) or asg.get('id') != assignment:
            raise Refused(
                refusal_code,
                detail=(f"Pod folder objective {obj_id} persisted binding did not verify assignment {assignment}; "
                        f"refusing."),
            )
    return persisted


def _valid_boot_id(value):
    return isinstance(value, str) and UUID.fullmatch(value) is not None


def _recorded_process_state(record):
    """Classify a recorded Analyst process as 'live', 'gone', or 'uncertain' using exact PID/start_ticks/boot_id proof."""
    if not isinstance(record, dict):
        return 'uncertain'
    rec_boot = record.get('boot_id')
    rec_proc = record.get('process')
    if not _valid_boot_id(rec_boot) or not _identity(rec_proc):
        return 'uncertain'
    try:
        cur_boot = boot_id()
    except OSError:
        return 'uncertain'
    if not _valid_boot_id(cur_boot):
        return 'uncertain'
    if rec_boot != cur_boot:
        return 'gone'
    try:
        obs = identity(rec_proc['pid'])
    except (FileNotFoundError, ProcessLookupError):
        return 'gone'
    except (OSError, ValueError, TypeError, Refused):
        return 'uncertain'
    if not _identity(obs) or obs['pid'] != rec_proc['pid']:
        return 'uncertain'
    if obs['start_ticks'] == rec_proc['start_ticks']:
        return 'live'
    return 'gone'


def _repo_task_claim_lock_name(repo, task):
    """Deterministic per-(repo, task) flock filename under ce-dev-analysts status root (no durable claim state)."""
    digest = hashlib.sha256(f'{repo}\0{task}'.encode()).hexdigest()[:32]
    return f'claim-{digest}.lock'


def analyst_workspace_status_root():
    """Return the fixed status root shared by native Lab workspaces."""
    from om_roles_thin import status_path

    return status_path(ANALYSTS_STATUS_PROJECT, '0' * 32).parents[1]


_ANALYST_SCAN_MAX_DIRS = 512
_ANALYST_SCAN_MAX_FILES_PER_DIR = 64


def scan_folder_analyst_records(status_root=None) -> dict:
    """Strictly read-only scan of validated Lab Analyst `.analyst` records keyed by workspace instance."""
    import om_core as c
    from om_roles_thin import RecordError, status_directory

    root = pathlib.Path(status_root) if status_root is not None else analyst_workspace_status_root()
    try:
        parent_fd = status_directory(root, create=False)
    except FileNotFoundError:
        return {'ok': True, 'code': None, 'detail': None, 'records': [], 'errors': []}
    except (PermissionError, OSError, RecordError, ValueError) as exc:
        msg = f'Analyst records directory could not be read: {exc}'
        return {'ok': False, 'code': 'analyst_records_unreadable', 'detail': msg, 'records': [],
                'errors': [{'workspace_dir': str(root), 'file': None,
                            'code': 'analyst_records_unreadable', 'detail': msg}]}

    owner = c.uidgid()[0]
    records, errors = [], []
    try:
        try:
            entries = sorted(name for name in os.listdir(parent_fd) if name.startswith('ws-'))
        except OSError as exc:
            msg = f'Could not list Analyst workspace directories: {exc}'
            return {'ok': False, 'code': 'analyst_records_unreadable', 'detail': msg, 'records': [],
                    'errors': [{'workspace_dir': str(root), 'file': None,
                                'code': 'analyst_records_unreadable', 'detail': msg}]}
        if len(entries) > _ANALYST_SCAN_MAX_DIRS:
            msg = f'Analyst workspace directory count exceeds scan bound ({_ANALYST_SCAN_MAX_DIRS}).'
            return {'ok': False, 'code': 'analyst_records_unreadable', 'detail': msg, 'records': [],
                    'errors': [{'workspace_dir': str(root), 'file': None,
                                'code': 'analyst_records_unreadable', 'detail': msg}]}
        for entry in entries:
            sib_fd = None
            try:
                sib_fd = os.open(entry, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent_fd)
                info = os.fstat(sib_fd)
                if info.st_uid != owner or (info.st_mode & 0o077):
                    raise ValueError('Unsafe Analyst workspace status directory.')
                names = sorted(name for name in os.listdir(sib_fd) if name.endswith('.analyst'))
                if len(names) > _ANALYST_SCAN_MAX_FILES_PER_DIR:
                    raise ValueError(f'Analyst workspace exceeds scan bound ({_ANALYST_SCAN_MAX_FILES_PER_DIR}).')
                for fname in names:
                    try:
                        rec, _ = _read_folder_status_entry(sib_fd, fname)
                    except (OSError, ValueError, RecursionError) as exc:
                        errors.append({'workspace_dir': entry, 'file': fname,
                                       'code': 'analyst_record_unreadable', 'detail': str(exc)})
                        continue
                    term = rec.get('terminal') if isinstance(rec, dict) else None
                    handle = term.get('handle') if isinstance(term, dict) else None
                    inc = term.get('incarnationId') if isinstance(term, dict) else None
                    wt_id = term.get('worktreeId') if isinstance(term, dict) else None
                    wt_path = term.get('worktreePath') if isinstance(term, dict) else None
                    tab_id = term.get('tabId') if isinstance(term, dict) else None
                    leaf_id = term.get('leafId') if isinstance(term, dict) else None
                    validated = _valid_folder_analyst_record(rec)
                    expected_name = (hashlib.sha256(handle.encode()).hexdigest()[:32] + '.analyst'
                                     if isinstance(handle, str) and HANDLE.fullmatch(handle) else None)
                    if (validated is None or expected_name != fname
                            or not _valid_clean_terminal_token(inc)
                            or not _valid_clean_terminal_token(tab_id, forbid_colon=True)
                            or not _valid_clean_terminal_token(leaf_id, forbid_colon=True)
                            or wt_id != rec.get('workspace_id')
                            or not isinstance(wt_path, str) or not wt_path.startswith('/')
                            or _workspace_status_key(rec['workspace_id']) != entry):
                        errors.append({'workspace_dir': entry, 'file': fname,
                                       'code': 'analyst_record_invalid',
                                       'detail': f'Analyst record {entry}/{fname} failed validation.'})
                        continue
                    records.append(rec)
            except (OSError, ValueError) as exc:
                errors.append({'workspace_dir': entry, 'file': None,
                               'code': 'analyst_record_unreadable', 'detail': str(exc)})
            finally:
                if sib_fd is not None:
                    os.close(sib_fd)
    finally:
        os.close(parent_fd)
    ok = not errors
    return {'ok': ok, 'code': None if ok else errors[0]['code'],
            'detail': None if ok else errors[0]['detail'], 'records': records, 'errors': errors}


def _analyst_record_session(rec: dict) -> str | None:
    """Return the retained provider session UUID recorded in a folder Analyst launch receipt."""
    from om_roles_thin import SESSION

    session = rec.get('provider_session')
    if isinstance(session, str) and SESSION.fullmatch(session):
        return session
    proj = rec.get('projection')
    nonce = proj.get('status_nonce') if isinstance(proj, dict) else None
    if isinstance(nonce, str) and re.fullmatch(r'[0-9a-f]{32}', nonce):
        formatted = f'{nonce[:8]}-{nonce[8:12]}-{nonce[12:16]}-{nonce[16:20]}-{nonce[20:]}'
        if SESSION.fullmatch(formatted):
            return formatted
    return None


def _write_owner_analyst_record(ws_dir, new_name, payload, *, remove_name=None, lock_dir_fd=None):
    """Atomically write an owner-owned 0600 Analyst workspace record."""
    import om_core as c
    from om_roles_thin import status_directory

    if len(payload) > _FOLDER_STATUS_MAX_BYTES:
        raise Refused('analyst_record_too_large')
    owner_uid, owner_gid = c.uidgid()
    dir_fd = status_directory(pathlib.Path(ws_dir), create=False)
    try:
        info = os.fstat(dir_fd)
        if info.st_uid != owner_uid or (info.st_mode & 0o077):
            raise OSError('Unsafe Analyst workspace status directory.')
        if lock_dir_fd is not None and not os.path.samestat(info, os.fstat(lock_dir_fd)):
            raise OSError('Analyst workspace status directory changed under lock.')
        tmp_name = f'.tmp-{os.getpid()}-{uuid.uuid4().hex[:12]}.part'
        fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=dir_fd)
        closed = False
        try:
            if os.geteuid() == 0:
                os.fchown(fd, owner_uid, owner_gid)
            view = memoryview(payload)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError('Short write on Analyst status record.')
                view = view[written:]
            os.fsync(fd)
            os.close(fd)
            closed = True
            os.replace(tmp_name, new_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except BaseException:
            if not closed:
                os.close(fd)
            with contextlib.suppress(OSError):
                os.unlink(tmp_name, dir_fd=dir_fd)
            raise
        if remove_name and remove_name != new_name:
            superseded_name = remove_name + '.superseded'
            with contextlib.suppress(FileNotFoundError):
                os.replace(remove_name, superseded_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            for existing in os.listdir(dir_fd):
                if existing.endswith('.analyst.superseded') and existing != superseded_name:
                    with contextlib.suppress(OSError):
                        os.unlink(existing, dir_fd=dir_fd)
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


class _LocalOrcaAdapter:
    """Non-root Orca adapter running `orca-ide` directly as the owner user (no systemd-run)."""

    def orca(self, *words, write=False, timeout=30, **_kwargs):
        import om_core as c
        from om_admin_fam_pod import parse_orca
        from om_orca_names import local_orca_env

        args = [str(w) for w in words]
        if '--environment' not in args and '--pairing-code' not in args:
            args += ['--environment', 'local']
        env = local_orca_env()

        def invoke(cmd):
            proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, env=env)
            return proc.returncode, proc.stdout, proc.stderr

        try:
            rc, out, err = c.orca_run(invoke, 'orca-ide', args)
        except subprocess.TimeoutExpired:
            return {'ok': False, 'code': 'orca_timeout', 'outage': True, 'message': 'Orca command timed out.'}
        except OSError as exc:
            return {'ok': False, 'code': 'orca_unavailable', 'outage': True, 'message': str(exc)}
        return parse_orca(rc, out, err, orchestration=bool(args) and args[0] == 'orchestration')


def stopped_analyst_twins(record, pane, *, proc=None):
    """Return only stopped provider PIDs pinned to this pane, cwd and current conversation."""
    import om_core as c
    from om_admin_fam_pod import LauncherScan
    from om_orca_restart import _current_claude_session, _session
    from om_roles_thin import (
        RecordError, agent_executable, is_phone_container_process, process_stat, provider_process, _rebind_live_process,
    )

    proc = PROC if proc is None else proc
    scan, owner = LauncherScan(), c.uidgid()[0]
    session, agent = _analyst_record_session(record), record['route']['agent']
    if (agent not in ('claude', 'codex')
            or (agent == 'claude' and not session)
            or pane.get('worktreePath') != record['terminal']['worktreePath']
            or pane.get('worktreeId') != record['workspace_id']):
        raise Refused('analyst_session_unproved')
    twins = []
    for path in proc.iterdir():
        scan.entry()
        if not path.name.isdecimal() or int(path.name) <= 1:
            continue
        pid = int(path.name)
        try:
            if scan.call(path.stat).st_uid != owner:
                continue
            raw = scan.call((path / 'stat').read_text)
            if raw.rpartition(')')[2].split()[:1] != ['T']:
                continue
            row = scan.call(process_stat, pid, proc=proc)
            if (row['uid'] != owner or is_phone_container_process(path, row, budget=scan)
                    or scan.call(os.readlink, path / 'cwd') != pane['worktreePath']
                    or not scan.call(analyst_pane_matches, path, pane, unique=True)):
                continue
            process = dict(pid=pid, start_ticks=row['start_ticks'])
            argv = scan.call(process_arguments, path)
            requested = _session(agent, argv)
            if agent == 'claude':
                if requested not in (None, session):
                    continue
                try:
                    pinned = scan.call(provider_process, pid, proc=proc)
                except RecordError as error:
                    if str(error) == 'The native provider executable is not an installed Claude version.':
                        continue  # A stopped shell or MCP server can share the pane and process group.
                    raise
                if pinned != process:
                    continue
                active = scan.call(_current_claude_session, process, pane['worktreePath'])
                if active is None:
                    raise Refused('analyst_session_unproved')
                if active != session:
                    continue
            elif (session is not None and requested != session) or not scan.call(
                    (path / 'exe').samefile, codex_runtime_paths(agent_executable('codex'))[1]):
                continue
            if (scan.call(process_stat, pid, proc=proc) != row
                    or scan.call((path / 'stat').read_text).rpartition(')')[2].split()[:1] != ['T']):
                raise Refused('analyst_session_unproved')
            twins.append(process)
        except (FileNotFoundError, ProcessLookupError):
            if scan.call(_rebind_live_process, pid, proc=proc) is not None:
                raise
    return twins


def _clear_analyst_twins(record, pane, *, proc, effect_check):
    """Pin before rechecking. A recycled PID, resumed process or moving pane never receives a signal."""
    import signal

    if not _analyst_record_session(record):
        raise Refused('analyst_session_unproved')
    for twin in stopped_analyst_twins(record, pane, proc=proc):
        fd = os.pidfd_open(twin['pid'])
        try:
            effect_check()
            if twin not in stopped_analyst_twins(record, pane, proc=proc):
                raise Refused('analyst_session_unproved')
            effect_check()
            signal.pidfd_send_signal(fd, signal.SIGKILL)
        finally:
            os.close(fd)


def _analyst_receipt_name(binding):
    return hashlib.sha256(binding['handle'].encode()).hexdigest()[:32] + '.analyst'


def _locked_analyst(fd, *, expected=None):
    names = [name for name in os.listdir(fd) if name.endswith('.analyst')]
    if len(names) != 1:
        raise Refused('analyst_record_changed')
    rec, _ = _read_folder_status_entry(fd, names[0])
    if (expected is not None and rec != expected) or names[0] != _analyst_receipt_name(rec['terminal']):
        raise Refused('analyst_record_changed')
    return rec


def _analyst_lineage(rec, pod_state_home=None):
    """The conversation of an open Analyst, or None for a fresh Codex/Antigravity seat.

    One that its plan or its Pod objective closed needs no other proof. A Claude Analyst always requires its saved
    conversation and never starts fresh by itself."""
    import om_agents

    old, session = rec['terminal'], _analyst_record_session(rec)
    route = rec['route']
    agent = om_agents.normalize(route.get('agent')) if isinstance(route, dict) else ''
    if agent == 'antigravity':
        session = None
    unproved = ((agent == 'claude' and not session) or not valid_analyst_route(route)
            or agent not in ('claude', 'codex', 'antigravity')
            or not _identity(rec.get('process')) or not _valid_boot_id(rec.get('boot_id'))
            or rec.get('dispatcher_role') not in ('director', 'lead')
            or rec.get('analyst_scope', DEFAULT_ANALYST_SCOPE) not in ANALYST_SCOPES
            or rec.get('objective_delivery', 'none') != 'none'
            or old['worktreePath'] != str(analysts_root())
            or rec['objective'] != analyst_objective_id(
                old['worktreePath'], analyst_objective_binding(rec, old), rec['run'],
                task=rec['task_slug'], workspace_id=rec['workspace_id']))
    try:
        obj = _verify_persisted_folder_objective_binding(
            repository='folder-' + rec['analysts_project_id'], obj_id=rec['objective'], worktree=old['worktreePath'],
            run_id=rec['run'], workspace_selector=rec['workspace_selector'],
            workspace_instance_id=rec['workspace_instance_id'], pod_state_home=pod_state_home, include_ended=True)
    except Refused:
        if not unproved:
            raise
        obj = None  # The record itself is the problem to name.
    if obj and (obj.get('state') in ('closed', 'dropped') or analyst_plan_closed(rec)):
        raise Refused('analyst_seat_closed', detail='Its Pod objective or its plan is closed.')
    if unproved:
        raise Refused('analyst_session_unproved')
    if obj.get('state') != 'open':
        raise Refused('analyst_pod_open_failed')
    return session


def analyst_plan_closed(rec):
    """Whether the Analyst's PLAN.md says `Status: Closed`. No plan, or an unreadable one, does not."""
    import om_core as c
    from om_work.analyst_plans import plan_closed

    return plan_closed(c.HOME / 'evidence', rec['studied_repo'], rec['task_slug'], owner_uid=c.uidgid()[0])


def _analyst_record_closed(rec, pod_state_home=None) -> bool:
    """True only when the persisted Pod objective is readable and it or PLAN.md is closed; unreadable stays False."""
    old = rec.get('terminal')
    if not isinstance(old, dict) or not isinstance(old.get('worktreePath'), str):
        return False
    try:
        obj = _verify_persisted_folder_objective_binding(
            repository='folder-' + rec['analysts_project_id'], obj_id=rec['objective'], worktree=old['worktreePath'],
            run_id=rec['run'], workspace_selector=rec['workspace_selector'],
            workspace_instance_id=rec['workspace_instance_id'], pod_state_home=pod_state_home, include_ended=True)
    except (Refused, KeyError, OSError, ValueError):
        return False
    return bool(obj and (obj.get('state') in ('closed', 'dropped') or analyst_plan_closed(rec)))


def _analyst_tabs(rec, *others, designers=()):
    """Which tabs of the Analyst's workspace are its own, by its receipt or the conversation Orca saved for the pane.
    The tabs of its `designers` are proved not its own by their files."""
    from om_roles_thin import _RoleTabs

    tabs = _RoleTabs({'role': 'analyst', 'project': rec['studied_repo'], 'worktree': rec['terminal']['worktreePath'],
                      'workspace_id': rec['workspace_id'], 'provider_session': _analyst_record_session(rec)},
                     own=[{'terminal': pane['handle'],
                           **({'pane_key': f"{pane['tabId']}:{pane['leafId']}"}
                              if pane.get('tabId') and pane.get('leafId') else {})}
                          for pane in (rec['terminal'], *filter(None, others))],
                     other=[f"{pane['tabId']}:{pane['leafId']}" for pane in designers])
    tabs.designers = designers
    return tabs


def _prove_analyst_spare(adapter, runtime, row):
    """Only a separate, idle owner shell can sit beside the Analyst without a helper receipt."""
    import om_core as c
    import om_roles_thin as roles

    handle = row['handle']
    try:
        read = _orca_caller(adapter, runtime)
        binding = analyst_terminal_binding(row)
        shown = roles.live_terminal(adapter, handle, runtime)
        if (not shown or analyst_terminal_binding(shown) != binding or not row.get('ptyId')
                or shown.get('ptyId') != row['ptyId'] or shown.get('agentIdentity') not in (None, '', 'shell')
                or shown.get('workerId') or shown.get('taskId') or row.get('workerId') or row.get('taskId')
                or any(not isinstance(agent, dict) or agent.get('paneKey') == roles._RoleTabs.key(row)
                       or agent.get('terminalHandle') == handle
                       or agent.get('worktreeId') == row['worktreeId'] and not agent.get('paneKey')
                       for agent in _listed_agents(adapter, runtime))
                or _read_target_analyst_run(read, handle) is not None):
            raise ValueError
        roles.require_empty_composer(adapter, shown, runtime)
        pid = _startup_pty_root(read, shown)
        if not _startup_shell_process(binding, pid, owner_uid=c.uidgid()[0]):
            raise ValueError
    except (Refused, roles.RoleProblem, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        raise Refused('analyst_workspace_invalid', detail=f'Tab {handle} is not proved to be an idle shell '
                      'without an agent or Run. Inspect it before retrying.') from None


def _analyst_inventory(adapter, runtime, rec, tabs, *, reading=False):
    """Every tab, and those of this workspace that are not proved to be someone else's. A live Designer refuses.

    Only a first look (`reading`) at an Analyst that runs beside its Designer is let through: that is their normal work."""
    from om_roles_thin import recovery_inventory

    rows, _ = recovery_inventory(adapter, runtime)
    # The shared role classifier remembers tabs by pane key. A spare shell needs fresh
    # proof on each listing, even when its title already suggested a shell.
    beside = {row['handle'] for row in tabs.others(rows)
              if not row['connected'] or tabs.key(row) in tabs.foreign or tabs.saved(row)}
    for row in rows:
        if (row.get('worktreeId') == rec['workspace_id'] and row.get('connected') is True
                and row.get('agentIdentity') in (None, '', 'shell') and not tabs.own(row)
                and tabs.key(row) not in tabs.foreign):
            if (not tabs.here(row) or tabs.problem or any(other is not row and other.get('tabId') == row['tabId']
                                                         for other in rows)):
                raise Refused('analyst_workspace_invalid', detail=f"Check the identity of tab {row['handle']} before retrying.")
            _prove_analyst_spare(adapter, runtime, row)
            beside.add(row['handle'])
    own = [row for row in rows if row.get('worktreeId') == rec['workspace_id'] and row['handle'] not in beside]
    if (any(row.get('worktreePath') != rec['terminal']['worktreePath'] or row.get('executionHostId') != 'local'
            or row.get('workerId') or row.get('taskId') for row in own)
            or any(row['handle'] == rec['terminal']['handle'] and row not in own for row in rows)):
        raise Refused('analyst_workspace_invalid')
    if not (reading and len(own) == 1 and own[0]['connected'] and own[0].get('agentIdentity') not in (None, '', 'shell')):
        _require_no_live_designer(tabs, rows)
    return rows, own


def _require_no_live_designer(tabs, rows):
    if _designer_live(tabs.designers, rows):
        raise Refused('analyst_workspace_invalid', detail='A Designer of this workspace is still open.')


def _listed_agents(adapter, runtime):
    """Orca's whole list of agents, or a hold that a later pass may pass."""
    from om_resume_stopped import ResumeStoppedRefused, _local_agent_inventory
    from om_roles_thin import _rebind_read

    try:
        return _local_agent_inventory(_rebind_read(adapter, 'agent', 'list', runtime=runtime)[0])
    except ResumeStoppedRefused:
        raise Refused('terminal_list_incomplete', detail='The list of agents from Orca is not complete.') from None


def _designer_panes(fd):
    """The terminal that each Designer file of this workspace names. The file stays after its tab is gone."""
    panes = [_read_folder_status_entry(fd, name)[0].get('terminal')
             for name in sorted(os.listdir(fd)) if name.endswith('.designer')]
    if not all(map(_valid_terminal_binding_dict, panes)):
        raise Refused('analyst_workspace_invalid', detail='A Designer file of this workspace names no terminal.')
    return panes


def _designer_live(panes, rows):
    """Whether a Designer of this workspace may still work: Orca lists its tab, and not as a sleeping one."""
    from om_admin_fam_pod import is_processless_disconnected_terminal

    return any(row['handle'] == pane['handle'] or row.get('tabId') == pane['tabId']
               for row in rows if not is_processless_disconnected_terminal(row) for pane in panes)


def _analyst_run_seat(pane, runtime):
    from om_roles_thin import RunSeat

    return RunSeat(pane['handle'], pane['incarnationId'], pane['tabId'] + ':' + pane['leafId'],
                   pane['worktreePath'], runtime)


def _analyst_former(rec, *attempts):
    """The terminals this Analyst held its Run in: the receipt's, and those its start attempts name."""
    former = []
    for source in ({'terminal': rec['terminal']}, *filter(None, attempts)):
        if source.get('terminal'):
            former.append(dict(terminal=source['terminal']['handle'], incarnation=source['terminal']['incarnationId']))
        former += [row for row in source.get('former') or () if row not in former]
    return former


def _prove_fresh_analyst_absent(rec, target, boot, *, proc):
    """Prove that an Analyst without a saved conversation has no live old process or tab process."""
    import om_roles_thin as roles

    if rec['boot_id'] == boot:
        try:
            prior = roles._rebind_live_process(rec['process']['pid'], proc=proc)
        except (OSError, ValueError, roles.RecordError, roles.RoleProblem) as err:
            raise roles.RoleProblem(
                'waiting', 'tab_process_unverified',
                f"The earlier Analyst process {rec['process']['pid']} could not be read.",
            ) from err
        if prior and prior['start_ticks'] == rec['process']['start_ticks']:
            raise Refused('analyst_session_live', detail='The earlier Analyst process still runs.')
    seen = set()
    for pane in (rec['terminal'], target):
        if not isinstance(pane, dict):
            continue
        key = (pane.get('handle'), pane.get('tabId'), pane.get('leafId'))
        if key in seen or not all(key):
            continue
        seen.add(key)
        roles.prove_tab_unused(pane, None, worktree=rec['terminal']['worktreePath'], proc=proc)


def _check_fresh_analyst_route(adapter, route):
    """Verify via j3w1's Pod config (never root's) that a fresh Analyst's route is enabled and not paused or drained."""
    import om_agents
    import om_pod_reads as pod_reads
    import om_quota_handoff as qh

    norm = dict(route, agent=om_agents.normalize(route['agent']))
    if callable(getattr(adapter, 'call', None)):
        reader = lambda: _owner_pod_config(adapter)
    elif os.geteuid() == 0:
        reader = lambda: None
    else:
        reader = None
    raw_cfg = _read_pod_config_raw(pod_config_reader=reader)
    holds = qh.parse_pod_config_holds(raw_cfg)
    if not isinstance(holds, dict) or holds.get('ok') is not True:
        code = str((holds or {}).get('code') or 'unreadable')
        raise Refused('pod_config_' + code, detail='Could not verify Pod settings for this Analyst route.')
    parsed_routes = pod_reads.routes(raw_cfg)
    if parsed_routes is None or not parsed_routes.has(norm['agent'], norm['model'], norm['effort']):
        raise Refused('analyst_route_unavailable',
                      detail=f"The retained route {norm['agent']}/{norm['model']}/{norm['effort']} is not enabled in Pod.")
    paused = set(holds.get('paused_agents') or ())
    drained = set(holds.get('soft_drained_agents') or ())
    if any(target in paused or target in drained for target in qh._coordinator_hold_targets(norm)):
        raise Refused('analyst_route_unavailable',
                      detail=f"The retained route {norm['agent']}/{norm['model']}/{norm['effort']} is paused or drained in Pod.")


def _fresh_analyst_prompt(rec):
    """First message for a fresh-conversation Analyst after restart: names guide/brief, plan file, objective and old conversation loss."""
    import om_agents
    import om_core as c

    repo, task = rec['studied_repo'], rec['task_slug']
    evidence = c.HOME / 'evidence' / repo / rec['evidence_dir']
    plan = evidence / 'PLAN.md'
    route = rec['route']
    agent = om_agents.normalize(route['agent'])
    return (
        f'Your previous {agent} conversation is gone after a restart; this is a new conversation on the same Run '
        f"({rec['run']}) and open Pod objective ({rec['objective']}).\n"
        f'Read /usr/local/lib/om/templates/roles/analyst.md, your brief and RESUME.md if present in {evidence}, '
        f'and your plan file {plan}.\n'
        f"Repo: {repo}\n"
        f"Task: {task}\n"
        f"Objective: {rec['objective']}\n"
        f"Run: {rec['run']}\n"
        f"Workspace-Selector: {rec['workspace_selector']}\n"
        f"Scope: {rec.get('analyst_scope', DEFAULT_ANALYST_SCOPE)}\n"
        f"Route: {agent} {route['model']} {route['effort']}\n"
        f"Evidence: {evidence}\n"
        f"Plan: {plan}\n"
        'Run `orca orchestration check` to read any mail that waited while you were down, and continue your work.'
    )


def _prove_agy_analyst_process(adapter, runtime, rec, pane, *, proc):
    """Prove a live Antigravity Analyst from its bound receipt, native binary, argv, ancestry and browser-scope env."""
    import om_agents
    import om_core as c
    import om_roles_thin as roles
    from om_orca_restart import MAX_ENV, _bounded_words
    from om_toolchain import AGY_NO_UPDATE, agy_version_path

    binding = analyst_terminal_binding(pane)
    shown = roles.live_terminal(adapter, binding['handle'], runtime)
    if (not shown or analyst_terminal_binding(shown) != binding
            or om_agents.normalize(shown.get('agentIdentity')) != 'antigravity'):
        raise Refused('analyst_route_unknown')
    if rec['terminal'] != binding or rec['boot_id'] != boot_id():
        return None, None, False
    process = rec['process']
    pid = process['pid']
    pdir = pathlib.Path(proc) / str(pid)
    try:
        deadline = time.monotonic() + 10.0
        service = roles.orca_service_group_before(deadline)
        if not service:
            raise Refused('analyst_launch_unverified')
        _, control_group = service
        row = roles.process_stat(pid, proc=proc, include_session=True)
        if (row['uid'] != c.uidgid()[0] or row['start_ticks'] != process['start_ticks']
                or row['group'] != row['foreground'] or row['group'] <= 0 or not row['tty']
                or os.readlink(pdir / 'cwd') != binding['worktreePath']
                or not analyst_pane_matches(pdir, binding, unique=True)
                or not roles.in_orca_service(pid, control_group, proc=proc)):
            raise Refused('analyst_launch_unverified')
        executable = pathlib.Path(roles.agent_executable('antigravity')).resolve(strict=True)
        if not agy_version_path(executable) or not os.path.samefile(pdir / 'exe', executable.with_name('agy')):
            raise Refused('analyst_launch_unverified')
        argv = process_arguments(pdir)
        route = rec['route']
        expected, _ = profile_launch_argv('antigravity', str(executable), route['model'], route['effort'], role='analyst')
        # Running Analysts from before session trust still have just --model.
        if argv[1:] != expected[1:] and argv[1:] != expected[1:] + _analyst_agy_settings(binding['worktreePath']):
            raise Refused('analyst_launch_unverified')
        environ = _bounded_words(pdir / 'environ', MAX_ENV)
        scope = [word for word in environ if word.startswith('OM_BROWSER_SCOPE=')]
        role_env = [word for word in environ if word.startswith('OM_BROWSER_ROLE=')]
        owner = [word for word in environ if word.startswith('OM_OWNER_SESSION=')]
        if (scope != ['OM_BROWSER_SCOPE=' + role_browser_env('analyst')['OM_BROWSER_SCOPE']]
                or role_env != ['OM_BROWSER_ROLE=Analyst']
                or AGY_NO_UPDATE not in environ
                or len(owner) > 1 or owner == ['OM_OWNER_SESSION=1']):
            raise Refused('analyst_launch_unverified')
        if (roles.process_stat(pid, proc=proc, include_session=True) != row
                or not roles.in_orca_service(pid, control_group, proc=proc)
                or roles.orca_service_group_before(deadline) != service):
            raise Refused('analyst_launch_unverified')
    except (OSError, ValueError, KeyError, TypeError, AttributeError, roles.RecordError, roles.RoleProblem):
        raise Refused('analyst_launch_unverified') from None
    return process, argv, True


def _analyst_process_gaps(proc):
    """Check readability only. The provider may still be running before /exit."""
    import om_core as c
    from om_admin_fam_pod import LauncherScan
    from om_roles_thin import _MAX_SCAN_FDS, _rebind_live_process, is_phone_container_process

    scan, owner = LauncherScan(), c.uidgid()[0]
    blocked = []
    for path in proc.iterdir():
        scan.entry()
        if not path.name.isdecimal() or int(path.name) <= 1:
            continue
        pid = int(path.name)
        try:
            row = scan.call(_rebind_live_process, pid, proc=proc)
            if not row or row['uid'] != owner or is_phone_container_process(path, row, budget=scan):
                continue
            with scan.call((path / 'cmdline').open, 'rb') as stream:
                if not scan.call(stream.read, 1):
                    raise ValueError
            for index, entry in enumerate(scan.call((path / 'fd').iterdir)):
                if index >= _MAX_SCAN_FDS:
                    raise ValueError
                with contextlib.suppress(FileNotFoundError, ProcessLookupError):
                    scan.call(os.readlink, entry)
        except (OSError, ValueError):
            if scan.call(_rebind_live_process, pid, proc=proc) is None:
                continue
            name = ''
            with contextlib.suppress(OSError, UnicodeError):
                name = scan.call((path / 'comm').read_text).strip()
            blocked.append(f'{name} ({pid})' if re.fullmatch(r'[\w.()+-]{1,15}', name) else f'PID {pid}')
    return blocked


def _require_analyst_process_access(proc):
    """Root recovery needs the view of the owner who will consume the ticket."""
    import om_core as c
    from om_roles_thin import RoleProblem

    try:
        if os.geteuid() == 0:
            uid, gid = c.uidgid()
            result = subprocess.run(
                ['/usr/bin/python3', '-IB', '-c',
                 'import json,pathlib,sys; sys.path.insert(0,sys.argv[1]); '
                 'from om_coordinator_launch import _analyst_process_gaps; '
                 'print(json.dumps(_analyst_process_gaps(pathlib.Path(sys.argv[2]))))',
                 str(pathlib.Path(__file__).parent), str(proc)],
                user=uid, group=gid, extra_groups=(), env={'HOME': str(c.HOME), 'PATH': '/usr/bin'},
                stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=10)
            blocked = json.loads(result.stdout)
            if not isinstance(blocked, list) or not all(isinstance(name, str) for name in blocked):
                raise ValueError
        else:
            blocked = _analyst_process_gaps(proc)
    except (OSError, ValueError, RoleProblem, subprocess.SubprocessError):
        raise Refused('analyst_session_live', detail='Could not check process access as the owner. '
                      'Check the owner login and repeat the command.') from None
    if blocked:
        raise Refused('analyst_session_live', detail='The owner cannot read these processes: '
                      + ', '.join(blocked) + '. Save any remote work, end the SSH login, then repeat the command.')


def _consume_analyst_fence(fd, pending, ticket, fp, binding, process, route, dispatcher, scope, pod_state_home):
    """The in-pane launcher consumes one durable handoff under the same lock as normal admission."""
    import om_agents
    import om_roles_thin as roles
    from om_admin_store import canonical, digest

    rec = _locked_analyst(fd)
    norm_route = dict(route, agent=om_agents.normalize(route.get('agent'))) if isinstance(route, dict) else None
    rec_route = dict(rec['route'], agent=om_agents.normalize(rec['route'].get('agent'))) if isinstance(rec.get('route'), dict) else None
    if (not pending or not pending.get('runtime') or pending.get('kind') != 'fence_in_place'
            or pending.get('stage') != 'launching'
            or pending.get('ticket') != ticket or not ticket or pending.get('boot_id') != boot_id()
            or pending.get('prior') != digest(rec) or pending.get('terminal') not in (None, binding)
            or _valid_folder_analyst_record(rec, binding=rec['terminal'], fp=fp) is None
            or norm_route is None or norm_route != rec_route or dispatcher != rec['dispatcher_role']
            or scope != rec.get('analyst_scope', DEFAULT_ANALYST_SCOPE)
            or not analyst_pane_matches(PROC / str(process['pid']), binding, unique=True)):
        raise Refused('analyst_workspace_invalid')
    adapter, runtime = _LocalOrcaAdapter(), pending['runtime']
    session = _analyst_lineage(rec, pod_state_home)
    _check_cross_workspace_repo_task_claims(rec['workspace_id'], repo=fp['project'], task=fp['task'])
    _, own = _analyst_inventory(adapter, runtime, rec, _analyst_tabs(rec, binding, designers=_designer_panes(fd)))
    if (len(own) != 1 or analyst_terminal_binding(own[0]) != binding
            or _ANALYST_CLOSE_PENDING in os.listdir(fd)
            or own[0].get('agentIdentity') not in (None, '', 'shell')):
        raise Refused('analyst_workspace_invalid')
    if session is not None:
        _require_analyst_process_access(PROC)
        if not _prove_coordinator_session_absent(binding['worktreePath'], session, proc=PROC):
            raise Refused('analyst_session_live', detail='The recorded conversation may still be live. '
                          'Check the original tab before retrying.')
    else:
        if (pending.get('terminal') is not None
                or binding['handle'] == rec['terminal']['handle']
                or f"{binding['tabId']}:{binding['leafId']}" == f"{rec['terminal']['tabId']}:{rec['terminal']['leafId']}"):
            raise Refused('analyst_workspace_invalid')
        _prove_fresh_analyst_absent(rec, rec['terminal'], boot_id(), proc=PROC)
    _, generation = roles.run_seat_state(adapter, _analyst_run_seat(binding, runtime), rec['run'],
                                         former=pending['former'], generation=rec['run_generation'])
    projection = (direct_claude_status(binding['worktreePath'], session, project=fp['project'], task=fp['task'])[1]
                  if norm_route['agent'] == 'claude' else {})
    updated = dict(rec, terminal=binding, process=process, boot_id=boot_id(),
                   projection=projection, run_generation=generation, origin_terminal=rec.get('origin_terminal') or
                   {key: rec['terminal'][key] for key in ('handle', 'incarnationId')})
    if session is not None:
        updated['provider_session'] = session
    else:
        updated.pop('provider_session', None)
    directory = _analyst_workspace_status_dir(rec['workspace_id'])
    _write_owner_analyst_record(directory, _ANALYST_RECOVERY_ATTEMPT,
                                canonical(dict(pending, stage='published', terminal=binding, successor_digest=digest(updated))),
                                lock_dir_fd=fd)
    _write_owner_analyst_record(directory, _analyst_receipt_name(binding), canonical(updated),
                                remove_name=_analyst_receipt_name(rec['terminal']), lock_dir_fd=fd)
    return rec['topic'], session, projection


def _analyst_provider(adapter, runtime, rec, pane, *, proc):
    """Return the exact provider and whether it has the entire launch catalog."""
    import om_agents
    import om_roles_thin as roles
    from om_orca_restart import claude_inline_settings, claude_launch_options

    route, session = rec['route'], _analyst_record_session(rec)
    agent = om_agents.normalize(route['agent'])
    if agent == 'antigravity':
        return _prove_agy_analyst_process(adapter, runtime, rec, pane, proc=proc)
    if not pane or pane.get('agentIdentity') != agent:
        raise Refused('analyst_route_unknown')
    process, argv = roles._reopened_provider(pane, role='analyst', allow_unfenced=True, proc=proc)
    if session is not None:
        roles.require_exit_session(adapter, runtime, pane, argv, process, dict(provider_session=session), route)
    elif agent != 'codex':
        raise Refused('analyst_session_unproved')
    if agent == 'claude':
        options = claude_launch_options(argv)
        if options is None:
            raise Refused('analyst_route_unknown')
        expected = claude_seat_settings('analyst', route, rec['studied_repo'], rec['projection'], topic=rec['topic'])
        settings = claude_inline_settings(options)
        fenced = (settings is not None and roles.statusline_matches(settings.get('statusLine'), expected['statusLine'])
                  and settings == dict(expected, statusLine=settings['statusLine'])
                  and options.get('--model') == route['model']
                  and options.get('--effort') == route['effort']
                  and (options.get('--session-id') or options.get('--resume')) == session)
    else:
        expected = codex_start_arguments(argv[0], route['model'], route['effort']) + role_mcp_flags('analyst', 'codex')
        if session is not None:
            fenced = argv in (expected, [argv[0], 'resume', session, *expected[1:]])
        else:
            fenced = (argv == expected and rec['terminal'] == analyst_terminal_binding(pane)
                      and rec['boot_id'] == boot_id() and rec['process'] == process)
    if fenced:
        try:
            fenced = roles._reopened_provider(pane, role='analyst', proc=proc) == (process, argv)
        except roles.RoleProblem as exc:
            if exc.code != 'rebind_launch_unverified':
                raise
            fenced = False
    return process, argv, fenced


@contextlib.contextmanager
def _analyst_recovery_lock(workspace_id, *, create=True, status_root=None):
    """Serialize concurrent recovery passes for one Analyst workspace without holding seat.lock across exec."""
    import om_core as c
    from om_roles_thin import status_directory

    ws_dir = (_analyst_workspace_status_dir(workspace_id) if status_root is None
              else pathlib.Path(status_root) / _workspace_status_key(workspace_id))
    directory = status_directory(ws_dir, create=create)
    fd = None
    try:
        fd = os.open('recover.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=directory)
        if os.geteuid() == 0:
            os.fchown(fd, *c.uidgid())
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused('analyst_retitle_conflict',
                          detail='Another recovery pass is already running for this Analyst workspace.') from None
        yield
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        os.close(directory)


def _recover_analyst(adapter, runtime, rec, *, status_root, proc, effect_check, record_close, live_only=False, beside=(),
                     deadline=None):
    """Recover one open Lab objective. Only the child writes its launch receipt. No wait holds seat.lock.

    `live_only` finds an Analyst that runs with its settings, also in the caller's own tab, and gives it its Run and its
    receipt. It never types, closes or starts anything. `beside` names tabs of this workspace that are a Designer's."""
    session = _analyst_lineage(rec)
    ws = rec['workspace_id']
    pass_lock = contextlib.nullcontext() if live_only else _analyst_recovery_lock(
        ws, create=status_root is not None, status_root=status_root)
    with pass_lock:
        return _recover_analyst_locked(
            adapter, runtime, rec, session=session, status_root=status_root, proc=proc,
            effect_check=effect_check, record_close=record_close, live_only=live_only, beside=beside,
            deadline=deadline)


def _recover_analyst_locked(adapter, runtime, rec, *, session, status_root, proc, effect_check, record_close,
                            live_only=False, beside=(), deadline=None):
    import om_agents
    import om_roles_thin as roles
    from om_admin_fam_pod import _reply_runtime, is_processless_disconnected_terminal
    from om_admin_store import canonical, digest
    from om_orca_names import tab_title

    ws, old = rec['workspace_id'], rec['terminal']
    directory = (pathlib.Path(status_root) / _workspace_status_key(ws) if status_root is not None
                 else _analyst_workspace_status_dir(ws))
    adapter = roles.writes_checked(adapter, effect_check)
    boot = boot_id()
    route = rec['route']
    agent = om_agents.normalize(route['agent'])
    fresh = session is None

    def lock():
        return _analyst_workspace_lock(ws, create=status_root is not None, status_root=status_root)

    def save(fd, attempt):
        effect_check()
        _write_owner_analyst_record(directory, _ANALYST_RECOVERY_ATTEMPT, canonical(attempt), lock_dir_fd=fd)

    def current(binding):
        pane = roles.live_terminal(adapter, binding['handle'], runtime)
        if not pane or analyst_terminal_binding(pane) != binding or pane.get('workerId') or pane.get('taskId'):
            raise Refused('analyst_terminal_unknown')
        return pane

    def survivor_binding(pane, pending):
        binding = analyst_terminal_binding(pane)
        if ((binding['handle'] == old['handle'] and binding != old)
                or pending and pending['terminal'] != binding
                or not live_only and os.environ.get('ORCA_TERMINAL_HANDLE') == binding['handle']):
            raise Refused('analyst_terminal_unknown')
        return binding

    def before_effect():
        """From here on something is typed, closed or opened. Not while Orca cannot name its agents."""
        if live_only:
            raise Refused('analyst_launch_unverified', detail='The Analyst does not run with its launch settings.')
        _listed_agents(adapter, runtime)
        if session:
            _require_analyst_process_access(proc)

    def provider(record, pane, pending):
        try:
            return _analyst_provider(adapter, runtime, record, pane, proc=proc)
        except (Refused, roles.RoleProblem) as exc:
            # Orca's pane, the provider and its session can appear or disappear separately around exec and /exit.
            stage = pending and pending['stage']
            missing = exc.code in ('rebind_process_unverified', 'rebind_session_unavailable', 'rebind_route_unavailable')
            if (stage in ('published', 'exiting') and missing
                    or stage == 'published' and exc.code == 'analyst_route_unknown'
                    and pane.get('agentIdentity') in (None, '', 'shell')):
                raise Refused('analyst_attempt_pending') from exc
            raise

    def fenced_process(binding):
        process, _, fenced = provider(rec, current(binding), None)
        if not fenced:
            raise Refused('analyst_launch_unverified')
        return process

    def settle(fd, record, pane, proof, pending, code, *, release):
        binding = analyst_terminal_binding(pane)
        if (not proof[2] or (not fresh and stopped_analyst_twins(record, pane, proc=proc))
                or pending and record['process'] != proof[0]):
            raise Refused('analyst_launch_unverified')

        @contextlib.contextmanager
        def guard():
            _locked_analyst(fd, expected=record)
            if provider(record, current(binding), pending) != proof:
                raise Refused('analyst_session_unproved')
            yield

        def successor(generation):
            updated = dict(record, terminal=binding, process=proof[0], boot_id=boot, run_generation=generation)
            if binding != record['terminal']:
                updated.setdefault('origin_terminal', {key: old[key] for key in ('handle', 'incarnationId')})
            return updated

        # Asked before the Run moves and the attempt goes: a receipt that cannot be written changes nothing.
        if len(canonical(successor(record['run_generation'] + 1))) > _FOLDER_STATUS_MAX_BYTES:
            raise Refused('analyst_record_too_large')
        generation = roles.reassociate_run(
            adapter, _analyst_run_seat(binding, runtime), record['run'], generation=record['run_generation'],
            former=pending['former'] if pending else _analyst_former(record, expired), guard=guard)
        with guard():
            if not fresh and stopped_analyst_twins(record, pane, proc=proc):
                raise Refused('analyst_launch_unverified')
            updated = successor(generation)
            if len(canonical(updated)) > _FOLDER_STATUS_MAX_BYTES:
                raise Refused('analyst_record_too_large')
            if pending or expired:
                # The child already published its exact receipt. Retire the attempt before advancing its Run
                # generation so a crash cannot strand a digest of the previous generation.
                effect_check()
                os.unlink(_ANALYST_RECOVERY_ATTEMPT, dir_fd=fd)
                os.fsync(fd)
            if updated != record:
                effect_check()
                _write_owner_analyst_record(directory, _analyst_receipt_name(binding), canonical(updated),
                                            remove_name=_analyst_receipt_name(record['terminal']), lock_dir_fd=fd)
        release()
        notes = []
        if code == 'fenced_fresh_session' and not live_only:
            prompted, gap = _send_coordinator_prompt(
                binding['handle'], _fresh_analyst_prompt(updated), agent=agent,
                native=_orca_caller(adapter, runtime),
            )
            if not prompted:
                notes.append(f'The new conversation was not given its start message ({gap}).')
        left = ('' if live_only else roles.wake_waiting_mail(
            adapter, record['run'], binding['handle'], runtime,
            always=code not in ('already_live', 'relinked'), process=updated.get('process'), proc=proc))
        if left:
            notes.append(left)
        status = 'fresh' if code == 'fenced_fresh_session' else 'back'
        return dict(status=status, code=code, handle=binding['handle'], run_generation=generation,
                    associated=True, fenced=True, **({'message': ' '.join(notes)} if notes else {}))

    with contextlib.ExitStack() as lock_stack:
        fd = lock_stack.enter_context(lock())
        _locked_analyst(fd, expected=rec)
        pending = _read_analyst_attempt(fd)
        created_tab = (pending.get('created_terminal')
                       if isinstance(pending, dict) and pending.get('kind') == 'fence_in_place'
                       and pending.get('stage') == 'launching'
                       and isinstance(pending.get('created_terminal'), dict)
                       and isinstance(pending['created_terminal'].get('handle'), str) else None)
        tabs = _analyst_tabs(rec, (pending or {}).get('terminal'), created_tab,
                             designers=[*_designer_panes(fd), *beside])
        rows, own = _analyst_inventory(adapter, runtime, rec, tabs, reading=True)

        def close_os_created(row, created_ref, *, attempt_ticket, attempt_boot, attempt_runtime, all_rows):
            if (row.get('handle') != created_ref['handle'] or row.get('connected') is not False
                    or (created_ref.get('tabId') and row.get('tabId') != created_ref['tabId'])
                    or (created_ref.get('leafId') and row.get('leafId') != created_ref['leafId'])):
                raise Refused('analyst_attempt_pending')
            if attempt_boot == boot and attempt_ticket and _launcher_alive(attempt_ticket, proc=proc):
                raise Refused('analyst_attempt_pending')

            def _require_unowned_by_run_or_agent(candidate):
                current_run, _ = roles._rebind_read(adapter, 'orchestration', 'run-current', '--from',
                                                    candidate['handle'], runtime=runtime)
                if 'run' not in current_run or current_run['run'] is not None:
                    raise Refused('analyst_attempt_pending')
                pane_key = f"{candidate['tabId']}:{candidate['leafId']}"
                if any(not isinstance(agent_row, dict)
                       or (agent_row.get('paneKey') == pane_key and agent_row.get('state') != 'done')
                       for agent_row in _listed_agents(adapter, runtime)):
                    raise Refused('analyst_attempt_pending')

            if is_processless_disconnected_terminal(row):
                if (row.get('worktreeId') != rec['workspace_id']
                        or row.get('worktreePath') != old['worktreePath']
                        or row.get('orphaned') is True):
                    raise Refused('analyst_attempt_pending')
                _require_unowned_by_run_or_agent(row)
                roles.close_dead_tab(adapter, row, runtime, session=session, proc=proc,
                                     effect_check=effect_check, closed=record_close)
                return
            if attempt_runtime != runtime:
                raise Refused('analyst_attempt_pending')
            if created_ref.get('incarnationId') and row.get('incarnationId') != created_ref['incarnationId']:
                raise Refused('analyst_attempt_pending')

            def _same_created_row(candidate, inv_rows):
                return (isinstance(candidate, dict)
                        and candidate.get('handle') == created_ref['handle']
                        and candidate.get('connected') is False
                        and candidate.get('orphaned') is not True
                        and candidate.get('executionHostId') == 'local'
                        and candidate.get('worktreeId') == rec['workspace_id']
                        and candidate.get('worktreePath') == old['worktreePath']
                        and not candidate.get('workerId') and not candidate.get('taskId')
                        and candidate.get('agentIdentity') in (None, '', 'shell')
                        and bool(candidate.get('tabId')) and bool(candidate.get('leafId'))
                        and sum(r.get('tabId') == candidate.get('tabId') for r in inv_rows) == 1
                        and (not created_ref.get('tabId') or candidate.get('tabId') == created_ref['tabId'])
                        and (not created_ref.get('leafId') or candidate.get('leafId') == created_ref['leafId'])
                        and (not created_ref.get('incarnationId')
                             or candidate.get('incarnationId') == created_ref['incarnationId']))

            fresh_row = roles.live_terminal(adapter, row['handle'], runtime)
            if fresh_row is None:
                return
            if not _same_created_row(fresh_row, all_rows):
                raise Refused('analyst_attempt_pending')
            effect_check()
            roles.prove_tab_unused(fresh_row, session, worktree=old['worktreePath'], proc=proc)
            _require_unowned_by_run_or_agent(fresh_row)
            inv_before, _ = roles.recovery_inventory(adapter, runtime)
            fresh_row = roles.live_terminal(adapter, row['handle'], runtime)
            if fresh_row is None:
                return
            if not _same_created_row(fresh_row, inv_before):
                raise Refused('analyst_attempt_pending')
            close_reply = roles._local_role_call(adapter, 'terminal', 'close', '--terminal', fresh_row['handle'], write=True)
            if not isinstance(close_reply, dict) or close_reply.get('ok') is not True:
                raise Refused('analyst_attempt_pending')
            inv_after, _ = roles.recovery_inventory(adapter, runtime)
            if any(r.get('handle') == fresh_row['handle'] for r in inv_after):
                raise Refused('analyst_attempt_pending')
            left = roles.live_terminal(adapter, fresh_row['handle'], runtime)
            if left is not None:
                closed_reason = roles.operator_closed_reason(
                    left, fresh_row['handle'],
                    incarnation=fresh_row.get('incarnationId'),
                    pane_key=f"{fresh_row['tabId']}:{fresh_row['leafId']}",
                    session=session, worktree=old['worktreePath'], proc=proc,
                )
                if closed_reason is not None:
                    raise Refused('analyst_attempt_pending')
            record_close(fresh_row['handle'])

        # If an earlier OS-created launching attempt left a disconnected empty tab, prove it unused and close it.
        if (created_tab is not None and not live_only
                and (pending.get('boot_id') != boot
                     or (pending.get('ticket') and not _launcher_alive(pending['ticket'], proc=proc)))):
            dead_created = [
                tab for tab in own if tab.get('connected') is False
                and tab.get('handle') == created_tab['handle']
                and (not created_tab.get('tabId') or tab.get('tabId') == created_tab['tabId'])
                and (not created_tab.get('leafId') or tab.get('leafId') == created_tab['leafId'])
            ]
            if len(dead_created) == 1:
                before_effect()
                close_os_created(dead_created[0], created_tab, attempt_ticket=pending.get('ticket'),
                                 attempt_boot=pending.get('boot_id'), attempt_runtime=pending.get('runtime'),
                                 all_rows=rows)
                rows, own = _analyst_inventory(adapter, runtime, rec, tabs, reading=True)
        # The file stays until the seat is back or a new attempt replaces it, so a crash here loses nothing.
        # A start by hand leaves its file too. Once it published this very receipt it is over, and settled like an old one.
        expired = pending if pending is not None and (_analyst_attempt_published(pending, rec) or _analyst_attempt_expired(
            pending, rec, runtime, boot, no_tab=not own, proc=proc)) else None
        if expired:
            pending = None
        if pending is not None and pending.get('kind') != 'fence_in_place':
            # Whoever starts it by hand holds this lock until that start has published its receipt.
            leftover = Refused('analyst_attempt_pending', detail='A start by hand stopped halfway and left '
                               f'{directory / _ANALYST_RECOVERY_ATTEMPT}. Nothing is started beside it.')
            leftover.outcome = 'held'
            raise leftover
        if pending is not None and (
                pending.get('runtime') != runtime or pending.get('boot_id') != boot or pending.get('stage') not in ('published', 'exiting')
                or pending.get('successor_digest' if pending.get('stage') == 'published' else 'prior') != digest(rec)):
            raise Refused('analyst_attempt_pending')
        if _ANALYST_CLOSE_PENDING in os.listdir(fd):
            raise Refused('analyst_workspace_invalid')
        if len(own) == 2 and pending is None and not live_only:
            # A rekeyed placeholder can survive alongside the already fenced Analyst.
            live = [tab for tab in own if tab['connected']]
            placeholders = [tab for tab in own if is_processless_disconnected_terminal(tab)
                            and all(tab.get(key) == old[key]
                                    for key in ('worktreeId', 'worktreePath', 'tabId', 'leafId'))]
            if len(live) == 1 and len(placeholders) == 1:
                target = survivor_binding(live[0], pending)
                if provider(rec, current(target), pending)[2]:
                    roles.run_seat_state(adapter, _analyst_run_seat(target, runtime), rec['run'],
                                         generation=rec['run_generation'], former=_analyst_former(rec, expired))
                    dead = placeholders[0]
                    current_run, _ = roles._rebind_read(adapter, 'orchestration', 'run-current', '--from',
                                                        dead['handle'], runtime=runtime)
                    if 'run' not in current_run or current_run['run'] is not None:
                        raise Refused('analyst_workspace_invalid')
                    before_effect()
                    roles.close_dead_tab(
                        adapter, dead, runtime, session=session, proc=proc, effect_check=effect_check,
                        live_seat=(target['handle'], lambda: fenced_process(target)), closed=record_close)
                    rows, own = _analyst_inventory(adapter, runtime, rec, tabs)
                    if len(own) != 1 or analyst_terminal_binding(own[0]) != target:
                        raise Refused('analyst_workspace_invalid')
        # A live tab is proved by its provider below. A sleeping one is closed only when it is the seat's own.
        tabs.require_known([row for row in rows if row.get('connected') is False])
        if len(own) > 1:
            raise Refused('analyst_workspace_invalid', detail='Several tabs of this workspace may be the Analyst: '
                          + ', '.join(row['handle'] for row in own))
        pane = own[0] if own else None
        if pane and pane['connected'] is False:
            before_effect()
            if fresh:
                _prove_fresh_analyst_absent(rec, pane, boot, proc=proc)
                _check_fresh_analyst_route(adapter, route)
            roles.close_dead_tab(adapter, pane, runtime, session=session, proc=proc,
                                 effect_check=effect_check, closed=record_close)
            pane = None
        if pane:
            binding = survivor_binding(pane, pending)
            pane = current(binding)
            roles.run_seat_state(adapter, _analyst_run_seat(binding, runtime), rec['run'],
                                 generation=rec['run_generation'],
                                 former=_analyst_former(rec, pending, expired))
            if pane.get('agentIdentity') not in (None, '', 'shell'):
                proof = provider(rec, pane, pending)
                if pending and pending['stage'] == 'exiting':
                    raise Refused('analyst_attempt_pending')
                if proof[2]:
                    if not live_only and not fresh:
                        _clear_analyst_twins(rec, pane, proc=proc, effect_check=effect_check)
                    settled_code = (
                        'fenced_fresh_session' if (fresh and pending and pending.get('stage') == 'published')
                        else ('already_live' if binding == old else 'relinked')
                    )
                    return settle(fd, rec, pane, proof, pending, settled_code, release=lock_stack.close)
                if fresh:
                    raise Refused('analyst_launch_unverified',
                                  detail='A live Analyst without a saved conversation is held for inspection.')
                before_effect()
                _require_no_live_designer(tabs, rows)
                if pending:
                    raise Refused('analyst_launch_unverified')
                if not roles._retained_session_file(session, {'worktree': old['worktreePath']}, route):
                    raise Refused('analyst_session_unproved')
                if not roles._pane_turn_idle(adapter, pane):
                    raise Refused('seat_mid_turn')
                roles.run_seat_state(adapter, _analyst_run_seat(binding, runtime), rec['run'],
                                     generation=rec['run_generation'], former=_analyst_former(rec, expired))
                fresh_pane = current(binding)
                if _analyst_provider(adapter, runtime, rec, fresh_pane, proc=proc) != proof:
                    raise Refused('analyst_session_unproved')
                roles.require_empty_composer(adapter, fresh_pane, runtime)
                pending = dict(kind='fence_in_place', stage='exiting', terminal=binding, process=proof[0],
                               runtime=runtime, boot_id=boot, prior=digest(rec), former=_analyst_former(rec, expired))
                save(fd, pending)
                roles._local_role_call(adapter, 'terminal', 'send', '--terminal', binding['handle'],
                                       '--text', '/exit', '--enter', write=True)
                pane = roles.live_terminal(adapter, binding['handle'], runtime)
        before_effect()
        if pending:
            if pending['stage'] != 'exiting':
                raise Refused('analyst_attempt_pending')
            live = roles._rebind_live_process(pending['process']['pid'], proc=proc)
            if live and live['start_ticks'] == pending['process']['start_ticks']:
                raise Refused('analyst_attempt_pending')
            if pane and pane.get('connected') is False:
                rows, own = _analyst_inventory(adapter, runtime, rec, tabs)
                roles.close_dead_tab(adapter, pane, runtime, session=session, proc=proc,
                                     effect_check=effect_check, closed=record_close)
                pane = None
        target = pending['terminal'] if pending else old
        if pane and analyst_terminal_binding(pane) != target:
            raise Refused('analyst_terminal_unknown')
        if fresh:
            if pane:
                _prove_fresh_analyst_absent(rec, pane, boot, proc=proc)
                raise Refused('analyst_terminal_unknown',
                              detail='An Analyst without a saved conversation starts fresh only after its old tab is gone.')
            _prove_fresh_analyst_absent(rec, target, boot, proc=proc)
            _check_fresh_analyst_route(adapter, route)
        else:
            if not roles._retained_session_file(session, {'worktree': old['worktreePath']}, route):
                raise Refused('analyst_session_unproved')
            _clear_analyst_twins(rec, target, proc=proc, effect_check=effect_check)
            prior = (roles._rebind_live_process(rec['process']['pid'], proc=proc) if rec['boot_id'] == boot else None)
            if ((prior and prior['start_ticks'] == rec['process']['start_ticks'])
                    or not _prove_coordinator_session_absent(old['worktreePath'], session, proc=proc)):
                raise Refused('analyst_session_live', detail='The recorded conversation may still be live. '
                              'Check the original tab before retrying.')
        former = _analyst_former(rec, pending, expired)
        if pane:
            roles.require_idle_shell(adapter, current(target), runtime, proc=proc)
            roles.run_seat_state(adapter, _analyst_run_seat(target, runtime), rec['run'],
                                 generation=rec['run_generation'], former=former)
        else:
            roles.run_source_state(adapter, rec['run'], runtime=runtime, worktree=old['worktreePath'],
                                   generation=rec['run_generation'], former=former)
        ticket = secrets.token_hex(16)
        command = shlex.join(['/usr/bin/python3', '-I', '/usr/local/lib/om/bin/om-coordinator-launch',
                              'start', '--role', 'analyst', '--fence-in-place', '--launch-ticket', ticket,
                              '--repo', rec['studied_repo'], '--task', rec['task_slug'], '--dispatcher', rec['dispatcher_role'],
                              '--analyst-scope', rec.get('analyst_scope', DEFAULT_ANALYST_SCOPE),
                              route['agent'], route['model'], route['effort']])
        title = tab_title('analyst', model=route['model'], effort=route['effort'])
        _locked_analyst(fd, expected=rec)
        _, own = _analyst_inventory(adapter, runtime, rec, tabs)
        if (not pane and own) or (pane and (len(own) != 1 or analyst_terminal_binding(own[0]) != target)):
            raise Refused('analyst_workspace_invalid')
        if pane:
            roles.require_idle_shell(adapter, current(target), runtime, proc=proc)
        if fresh:
            _prove_fresh_analyst_absent(rec, target, boot, proc=proc)
        # The folder is shared, so other Analysts and Designers may be listed for it. Only the own tab counts.
        if any(not isinstance(row, dict) or row.get('paneKey') in tabs.keys and row.get('state') != 'done'
               for row in _listed_agents(adapter, runtime)):
            raise Refused('analyst_session_live', detail='Orca still lists a session in the tab of this Analyst.')
        save(fd, dict(kind='fence_in_place', stage='launching', ticket=ticket, prior=digest(rec),
                      terminal=target if pane else None, runtime=runtime, boot_id=boot, former=former))

    # The child takes the same lock, including when Orca starts it before create returns.
    if pane:
        handle = target['handle']
        roles._local_role_call(adapter, 'terminal', 'send', '--terminal', handle,
                               '--text', 'exec ' + command, '--enter', write=True)
    else:
        created = roles._local_role_call(adapter, 'terminal', 'create', '--worktree', rec['workspace_selector'],
                                         '--title', title, '--command', 'exec ' + command, write=True)
        if _reply_runtime(created) != runtime:
            raise Refused('analyst_attempt_pending')
        created_term = roles._native_field(created, 'terminal') or {}
        handle = created_term.get('handle')
        if not HANDLE.fullmatch(str(handle)):
            raise Refused('analyst_attempt_pending')
        created_ref = {'handle': handle}
        if all(isinstance(created_term.get(key), str) and created_term[key] for key in ('tabId', 'leafId')):
            created_ref.update(tabId=created_term['tabId'], leafId=created_term['leafId'])
        if isinstance(created_term.get('incarnationId'), str) and created_term['incarnationId']:
            created_ref['incarnationId'] = created_term['incarnationId']
        with lock() as record_fd:
            current_attempt = _read_analyst_attempt(record_fd)
            if (isinstance(current_attempt, dict) and current_attempt.get('ticket') == ticket
                    and current_attempt.get('stage') == 'launching'):
                save(record_fd, dict(current_attempt, created_terminal=created_ref))
    roles._wait_seat_ready(adapter, handle, deadline=deadline)
    with contextlib.ExitStack() as lock_stack:
        fd = lock_stack.enter_context(lock())
        saved, pending = _locked_analyst(fd), _read_analyst_attempt(fd)
        if (not pending or pending.get('ticket') != ticket or pending.get('stage') != 'published'
                or pending.get('successor_digest') != digest(saved) or saved['terminal']['handle'] != handle):
            if (not pane and isinstance(pending, dict) and pending.get('ticket') == ticket
                    and pending.get('stage') == 'launching'):
                with contextlib.suppress(OSError, ValueError, roles.RoleProblem, Refused):
                    inv, _ = roles.recovery_inventory(adapter, runtime)
                    dead = next((row for row in inv if row.get('handle') == handle and row.get('connected') is False), None)
                    if dead is not None:
                        close_os_created(dead, created_ref, attempt_ticket=ticket, attempt_boot=boot,
                                         attempt_runtime=runtime, all_rows=inv)
                        effect_check()
                        os.unlink(_ANALYST_RECOVERY_ATTEMPT, dir_fd=fd)
                        os.fsync(fd)
            if session:
                _require_analyst_process_access(proc)
            raise Refused('analyst_attempt_pending')
        pane = current(saved['terminal'])
        proof = provider(saved, pane, pending)
        if saved['process'] != proof[0]:
            raise Refused('analyst_launch_unverified')
        code = ('fenced_fresh_session' if fresh
                else ('fenced_in_place' if target['handle'] == handle else 'fenced_session_resumed'))
        return settle(fd, saved, pane, proof, pending, code, release=lock_stack.close)


#: Holds of an Analyst that end by themselves: a busy seat, a start or an exit that still runs, a taken lock.
_ANALYST_WAITS = frozenset((
    'seat_mid_turn', 'composer_state_unverified', 'unsent_composer_text', 'analyst_attempt_pending', 'analyst_session_live',
    'terminal_list_incomplete', 'shell_not_idle', 'analyst_launch_unverified', 'run_use_unverified',
    'analyst_retitle_conflict', 'pod_config_unreadable'))


def relink_restored_analysts(*, native=None, status_root=None, proc=pathlib.Path('/proc'),
                             workspace_instance_id=None, expected_record=None, effect_check=None, on_item=None,
                             live_only=False, beside=(), deadline=None, skip_labels=frozenset(),
                             prior_items=()) -> dict:
    """Bring the Analysts back, or only the one of a workspace: each by the one way `_recover_analyst`.

    `effect_check` is asked right before each effect. Once it refuses, the pass ends with the items so far and the
    refusal in `fenced`. `live_only` and `beside`: see `_recover_analyst`."""
    from om_admin import Refusal
    from om_admin_fam_pod import Native, _reply_runtime
    from om_roles_thin import RoleProblem, answers_noted

    scan = scan_folder_analyst_records(status_root=status_root)
    if not scan['records']:
        if workspace_instance_id is not None:
            return {
                'ok': False,
                'items': [{'workspace_instance_id': workspace_instance_id,
                           'label': f'analyst {workspace_instance_id}',
                           'status': 'held', 'code': 'analyst_record_not_found',
                           'message': f'No Analyst record found for workspace {workspace_instance_id}.'}],
                'errors': scan['errors'],
            }
        return {'ok': scan['ok'], 'items': [], 'errors': scan['errors']}
    adapter = native or (Native('os') if os.geteuid() == 0 else _LocalOrcaAdapter())
    reply = adapter.orca('terminal', 'list', '--environment', 'local', '--limit', '1000')
    result = reply.get('result') if isinstance(reply, dict) and reply.get('ok') else None
    terms = result.get('terminals') if isinstance(result, dict) else None
    runtime = _reply_runtime(reply) if isinstance(reply, dict) else None
    host_scope = result.get('hostScope') if isinstance(result, dict) else None
    complete_list = (
        isinstance(terms, list) and bool(runtime)
        and result.get('truncated') is False
        and result.get('totalCount') == len(terms)
        and isinstance(host_scope, dict)
        and 'local' in (host_scope.get('hostIds') or ())
        and not host_scope.get('omittedHostIds')
    )
    if not complete_list:
        return {'ok': False, 'items': [], 'errors': scan['errors'] + [
            {'code': 'terminal_list_incomplete', 'detail': 'Orca terminal list was incomplete or unverified for Analyst relink.'}
        ]}
    by_ws_inst: dict[str, list[dict]] = {}
    for rec in scan['records']:
        by_ws_inst.setdefault(rec['workspace_instance_id'], []).append(rec)

    if workspace_instance_id is not None:
        if workspace_instance_id not in by_ws_inst:
            return {
                'ok': False,
                'items': [{'workspace_instance_id': workspace_instance_id,
                           'label': f'analyst {workspace_instance_id}',
                           'status': 'held', 'code': 'analyst_record_not_found',
                           'message': f'No Analyst record found for workspace {workspace_instance_id}.'}],
                'errors': scan['errors'],
            }
        target_ws_insts = [workspace_instance_id]
    else:
        target_ws_insts = sorted(by_ws_inst)

    prior_by_label = {item['label']: dict(item) for item in prior_items if isinstance(item, dict) and item.get('label')}
    items = []
    for ws_inst in target_ws_insts:
        recs = by_ws_inst[ws_inst]
        if len(recs) != 1:
            items.append({'workspace_instance_id': ws_inst, 'label': f'analyst {ws_inst}',
                          'status': 'held', 'code': 'conflicting_analyst_records',
                          'message': 'Multiple .analyst records exist for the same workspace instance.'})
            continue
        rec = recs[0]
        seat_label = f"analyst {rec['studied_repo']}/{rec['task_slug']}"
        if seat_label in skip_labels and seat_label in prior_by_label:
            items.append(prior_by_label[seat_label])
            continue
        if expected_record is None and scan['ok'] and _analyst_record_closed(rec):
            item = dict(workspace_instance_id=ws_inst, label=seat_label, old_handle=rec['terminal']['handle'],
                        status='skipped', code='analyst_seat_closed',
                        message='Its Pod objective or its plan is closed.', waiting=False, seconds=0.0)
            items.append(item)
            if on_item:
                on_item(item)
            continue
        if deadline is not None and time.monotonic() >= deadline:
            item = dict(workspace_instance_id=ws_inst, label=seat_label, old_handle=rec['terminal']['handle'],
                        status='held', code='recovery_time_limit', waiting=True, seconds=0.0,
                        message='Recovery reached its time limit before this seat was checked.')
            items.append(item)
            if on_item:
                on_item(item)
            continue
        if expected_record is not None and rec != expected_record:
            items.append({'workspace_instance_id': ws_inst, 'label': seat_label,
                          'status': 'held', 'code': 'analyst_record_changed',
                          'message': 'The Analyst record changed before reconciliation.'})
            continue
        began = time.monotonic()
        item = dict(workspace_instance_id=ws_inst, label=seat_label, old_handle=rec['terminal']['handle'], status='held')
        noted = answers_noted(adapter)
        items.append(item)
        try:
            if not effect_check or not scan['ok']:
                raise Refused('analyst_workspace_invalid')
            item.update(_recover_analyst(
                noted, runtime, rec, status_root=status_root, proc=proc, effect_check=effect_check, live_only=live_only,
                beside=beside, deadline=deadline,
                record_close=lambda handle: item.setdefault('closed_restored_tabs', []).append(handle)))
        except Refusal as refused:
            item.update(code=refused.code, message=str(refused))
            return dict(ok=False, items=items, errors=scan['errors'], fenced=refused.code)
        except (RoleProblem, Refused) as exc:
            closed, outcome = exc.code == 'analyst_seat_closed', getattr(exc, 'outcome', None)
            message = getattr(exc, 'detail', None) or str(exc)
            if message == 'seat_mid_turn':
                message = 'The Analyst is still working. Wait and repeat the command when the turn ends.'
            elif message == 'analyst_attempt_pending':
                message = 'An Analyst start or exit is still unconfirmed. Check the tab and repeat the command once it settles.'
            item.update(status='skipped' if closed else 'held', code=exc.code,
                        message=message,
                        waiting=outcome == 'waiting' or exc.code in _ANALYST_WAITS and not (
                            exc.code == 'analyst_attempt_pending' and outcome == 'held'))
        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
            item.update(code='analyst_readback_unverified', message='The Analyst recovery could not be verified.')
        if item['status'] == 'held' and noted.unanswered:
            item['waiting'] = True
        item['seconds'] = time.monotonic() - began
        if on_item:
            on_item(item)

    ok = scan['ok'] and all(item['status'] in ('back', 'fresh', 'skipped') for item in items)
    return {'ok': ok, 'items': items, 'errors': scan['errors']}


def _try_auto_relink_analyst(native, workspace_instance_id, *, expected_record=None, live_only=True, beside=()):
    """Bring one Analyst back for a command that hit its stale `.analyst` record, or None when that could not run."""
    if not _valid_instance_id(workspace_instance_id):
        return None
    if native is not None and not callable(getattr(native, 'orca', None)):
        return None
    try:
        return relink_restored_analysts(
            native=native, workspace_instance_id=workspace_instance_id, expected_record=expected_record,
            effect_check=lambda: None, live_only=live_only, beside=beside,
        )
    except (OSError, ValueError, Refused, subprocess.TimeoutExpired):
        return None


def _analyst_workspace_status_dir(workspace_id):
    return analyst_workspace_status_root() / _workspace_status_key(workspace_id)


@contextlib.contextmanager
def _analyst_workspace_lock(workspace_id, *, repo=None, task=None, create=True, status_root=None):
    """Serialize receipt changes and optionally lock the active (repo, task) evidence-dir claim."""
    from om_roles_thin import status_directory

    ws_dir = (_analyst_workspace_status_dir(workspace_id) if status_root is None
              else pathlib.Path(status_root) / _workspace_status_key(workspace_id))
    directory = status_directory(ws_dir, create=create)
    fd = None
    parent_dir_fd = None
    claim_fd = None
    try:
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC
        if create:
            flags |= os.O_CREAT
        fd = os.open('seat.lock', flags, 0o600, dir_fd=directory)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if not create:
                raise Refused('analyst_retitle_conflict') from None
            raise Refused(
                'analyst_workspace_invalid',
                detail='Another Analyst launch is already admitting this folder workspace; create a separate non-root workspace instead of reusing one.',
            ) from None
        if repo is not None and task is not None:
            parent_dir_fd = status_directory(ws_dir.parent, create=True)
            claim_name = _repo_task_claim_lock_name(repo, task)
            claim_fd = os.open(
                claim_name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=parent_dir_fd,
            )
            try:
                fcntl.flock(claim_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Refused(
                    'analyst_workspace_invalid',
                    detail=(f'Another Analyst launch is already claiming {repo} · {task} '
                            f'(evidence_dir=analysts/{task}); wait or choose a distinct task slug.'),
                ) from None
        yield directory
    finally:
        if claim_fd is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(claim_fd, fcntl.LOCK_UN)
            os.close(claim_fd)
        if parent_dir_fd is not None:
            os.close(parent_dir_fd)
        if fd is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        os.close(directory)


def _check_workspace_records_unoccupied(dir_fd, fp, binding, *, replace_terminal=None):
    """Admit an empty workspace or recovery of its exact recorded, stopped Analyst."""
    from om_roles_thin import read_status_entry

    try:
        names = sorted(name for name in os.listdir(dir_fd) if name.endswith('.analyst'))
    except OSError:
        raise Refused(
            'analyst_workspace_invalid',
            detail='Could not inspect existing Analyst records in this folder workspace.',
        ) from None
    if not names:
        if replace_terminal is not None:
            raise Refused('analyst_workspace_invalid', detail='No recorded Analyst to replace in this workspace.')
        return None
    expected_name = analyst_status_path(
        binding['worktreePath'], replace_terminal or binding['handle'], workspace_id=fp['workspace_id'],
    ).name
    if len(names) != 1 or names[0] != expected_name:
        raise Refused(
            'analyst_workspace_invalid',
            detail='This non-root folder workspace is already occupied by another Analyst seat; create a separate non-root workspace.',
        )
    try:
        existing = read_status_entry(dir_fd, names[0])
    except (OSError, ValueError):
        raise Refused(
            'analyst_workspace_invalid',
            detail='Existing Analyst launch record in this folder workspace is unreadable or ambiguous; open a fresh non-root workspace.',
        ) from None
    old = existing.get('terminal') if isinstance(existing, dict) else None
    expected = (old == binding if replace_terminal is None else (
        isinstance(old, dict) and old.keys() == binding.keys()
        and all(isinstance(value, str) and value for value in old.values())
        and old['handle'] == replace_terminal and old['handle'] != binding['handle']
        and all(old[key] == binding[key] for key in ('worktreePath', 'worktreeId'))
    ))
    if not expected or _valid_folder_analyst_record(existing, binding=binding, fp=fp) is None:
        raise Refused(
            'analyst_workspace_invalid',
            detail='Existing Analyst launch record in this folder workspace does not match this exact seat; open a fresh non-root workspace.',
        )
    proc_state = _recorded_process_state(existing)
    if proc_state == 'live':
        raise Refused(
            'analyst_workspace_invalid',
            detail='This folder workspace pane already has a live Analyst process; refusing duplicate launch.',
        )
    if proc_state != 'gone':
        raise Refused(
            'analyst_workspace_invalid',
            detail='Existing Analyst process state in this folder workspace is uncertain; refusing ambiguous launch.',
        )
    return existing


def _closed_tab_facts(binding):
    """What a recorded terminal adds to the proof that its tab is closed."""
    if not isinstance(binding, dict):
        return {'incarnation': None, 'pane_key': None}
    tab, leaf = binding.get('tabId'), binding.get('leafId')
    pane_key = f'{tab}:{leaf}' if isinstance(tab, str) and tab and isinstance(leaf, str) and leaf else None
    return {'incarnation': binding.get('incarnationId'), 'pane_key': pane_key}


def _prove_analyst_recovery_pane(prior, shown, fp, *, adapter=None):
    """Join positive endpoint absence and a complete workspace layout to the receiver's PTY."""
    from om_admin_fam_pod import _reply_runtime
    from om_orca_proc import _service, in_orca_service_group
    from om_roles_thin import RoleProblem, _is_operator_close_pane, _native_field, _rebind_read, tab_closed_reason

    adapter = adapter or _LocalOrcaAdapter()
    old = prior['terminal']
    hold = 'The former Analyst or the receiving pane could not be proved safe for recovery.'
    try:
        missing = adapter.orca('terminal', 'show', '--terminal', old['handle'], timeout=5)
        runtime = _reply_runtime(missing)
        closed_reason = tab_closed_reason(
            missing, runtime, old['handle'], session=_analyst_record_session(prior),
            worktree=old.get('worktreePath'), proc=PROC, **_closed_tab_facts(old),
        )
        if closed_reason is not None:
            pane = _native_field(missing, 'terminal') if isinstance(missing, dict) else None
            detail = closed_reason if runtime and _is_operator_close_pane(pane, old['handle']) else hold
            raise Refused('analyst_workspace_invalid', detail=detail)
        if (_recorded_process_state(prior) != 'gone'
                or (prior['boot_id'] == boot_id() and not _process_positively_dead(prior['process'], proc=PROC))):
            pid = (prior.get('process') or {}).get('pid')
            raise Refused('analyst_workspace_invalid', detail=(
                f"Recorded process {pid} is still running or could not be proved gone for {old['handle']}."
                if pid is not None else hold))
        binding = analyst_terminal_binding(shown)
        if not _separate_live_panes(old, binding) or shown.get('agentIdentity') not in (None, '', 'shell'):
            raise ValueError(hold)

        def read(*args, **_kwargs):
            return _rebind_read(adapter, *args, runtime=runtime)[0]

        if not _single_startup_pane(read, shown, exclusive=True):
            raise ValueError(hold)
        root = _startup_pty_root(read, shown)
        service = _service()
        server = int(service['MainPID'])
        control_group = service.get('ControlGroup')
        snap, _, pty = _coordinator_kernel_state(os.getpid(), proc=PROC)
        if (service['ActiveState'] != 'active' or server <= 1 or root == server
                or not isinstance(control_group, str) or not control_group.startswith('/')
                or root != pty['session']['pid'] or identity(root) != pty['session']
                or not in_orca_service_group(root, control_group, proc=PROC)
                or _service() != service
                or not in_orca_service_group(root, control_group, proc=PROC)
                or snap['cwd'] != fp['analysts_root']
                or not analyst_pane_matches(PROC / str(os.getpid()), binding, unique=True)):
            raise ValueError(hold)
        return runtime, pty
    except Refused:
        raise
    except (RoleProblem, OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        raise Refused('analyst_workspace_invalid', detail=hold) from None


def _settled_analyst_predecessor(prior, fp, pod_runner, pod_state_home):
    """Only a dropped exact folder objective with positively settled assignments is eligible."""
    worktree = fp['analysts_root']
    objective, run = prior['objective'], prior['run']
    workspace = {key: fp[key] for key in ('workspace_selector', 'workspace_instance_id')}
    detail = pod_runner(['status', '--objective', objective, '--json'], cwd=worktree)
    _verify_pod_folder_objective(
        detail, obj_id=objective, worktree=worktree, run_id=run, states=('dropped',), **workspace,
    )
    persisted = _verify_persisted_folder_objective_binding(
        repository=f"folder-{fp['analysts_project_id']}", obj_id=objective, worktree=worktree, run_id=run,
        pod_state_home=pod_state_home, include_ended=True, **workspace,
    )
    assignments = detail.get('assignment_records')
    if (persisted.get('state') != 'dropped' or not isinstance(assignments, list)
            or any(not isinstance(row, dict) or type(row.get('void')) is not bool
                   or not isinstance(row.get('events'), list)
                   or not (row['void'] or any(isinstance(event, dict) and event.get('kind') == 'accepted'
                                              for event in row['events']))
                   for row in assignments)):
        raise Refused('analyst_pod_open_failed', detail='Settle every worker and drop the exact former Analyst objective.')


def _analyst_resume_session(prior, fp, route):
    """Prove an observed Claude conversation and hold while any current Claude writer is uncertain."""
    import om_core as c
    from om_admin_fam_pod import LauncherScan
    from om_orca_proc import session_file
    from om_orca_restart import _current_claude_session, _session
    from om_roles_thin import (
        RoleProblem, _claude_ugrep_arguments, _rebind_live_process, _session_descriptor_claim,
        agent_executable, is_phone_container_process, read_status_file, status_path,
    )

    hold = 'The recorded Claude session is unproved or may still be live. Use fresh recovery to start a new conversation.'
    session = _analyst_record_session(prior)
    recorded = prior.get('route') or {}
    if (session is None or route['agent'] != 'claude' or recorded.get('agent') != 'claude'
            or not valid_analyst_route(route)):
        raise Refused('analyst_workspace_invalid', detail=hold)
    projection = direct_claude_status(fp['analysts_root'], session, project=fp['project'], task=fp['task'])[1]
    if prior.get('projection') != projection:
        raise Refused('analyst_workspace_invalid', detail=hold)
    try:
        nonce = projection['status_nonce']
        status_file = status_path(fp['project'], nonce, fp['task'])
        try:
            sample = read_status_file(status_file)
        except FileNotFoundError:
            sample = None
        directory = pathlib.Path(c.env_values()['CLAUDE_CONFIG_DIR'])
        transcript = directory / 'projects' / re.sub(r'[^A-Za-z0-9]', '-', fp['analysts_root']) / (session + '.jsonl')
        session_file({'agent': 'claude', 'session': session, 'session_file': transcript}, home=c.HOME)
        info = transcript.stat()
        if info.st_size == 0:
            raise ValueError(hold)
        if sample is not None:
            observed = sample.get('observed_at')
            if (sample.get('schema') != 1 or sample.get('session_id') != session
                    or type(observed) not in (int, float) or not 0 < observed <= time.time()
                    or any(sample.get(key) not in (None, route[key], recorded.get(key)) for key in ('model', 'effort'))):
                raise ValueError(hold)

        scan = LauncherScan()
        uid = c.uidgid()[0]
        executable = pathlib.Path(agent_executable('claude')).resolve(strict=True)
        versions = executable.parent if executable.parent.name == 'versions' else None
        transcript_identity = {(info.st_dev, info.st_ino)}
        for path in PROC.iterdir():
            scan.entry()
            if not path.name.isdecimal() or int(path.name) <= 1:
                continue
            pid = int(path.name)
            row = scan.call(_rebind_live_process, pid, proc=PROC)
            if row is None or row['uid'] != uid or is_phone_container_process(path, row, budget=scan):
                continue
            try:
                exe = pathlib.Path(scan.call(os.readlink, path / 'exe').removesuffix(' (deleted)'))
                if exe != executable and exe.parent != versions and exe.name != 'claude':
                    continue
                argv = scan.call(process_arguments, path)
                if _claude_ugrep_arguments(argv):
                    continue
                proc_cwd = scan.call(os.readlink, path / 'cwd')
                current = scan.call(_current_claude_session, row, proc_cwd)
                if (current == session
                        or (current is None and proc_cwd == fp['analysts_root'])
                        or scan.call(_session, 'claude', argv) == session
                        or any(_session_descriptor_claim(
                            path, session, transcript_identity, budget=scan, check_transcript=True,
                        ))
                        or scan.call(_rebind_live_process, pid, proc=PROC) != row):
                    raise ValueError(hold)
            except FileNotFoundError:
                if scan.call(_rebind_live_process, pid, proc=PROC) is not None:
                    raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError, RoleProblem):
        raise Refused('analyst_workspace_invalid', detail=hold) from None
    return session, projection


def _take_analyst_replacement_run(record, handle, *, adapter, settled=False):
    """Hand the retained Run to this pane after verifying both terminal bindings.

    After `settled`, a hand recovery, the closed shell that settled the old objective may be the last holder. It counts
    as closed when Orca says so and no live process carries its handle or pane key."""
    from om_admin_fam_pod import _reply_runtime
    from om_roles_thin import (
        GONE_TERMINAL_CODES, RoleProblem, _is_operator_close_pane, _native_field,
        _role_run_binding, prove_tab_unused, tab_closed_reason,
    )

    def closed(terminal, *, check_record=False, **facts):
        shown = adapter.orca('terminal', 'show', '--terminal', terminal)
        rt = _reply_runtime(shown)
        codes = GONE_TERMINAL_CODES if settled else ('terminal_handle_stale',)
        reason = tab_closed_reason(shown, rt, terminal, codes=codes, proc=PROC, **facts)
        if reason is not None:
            pane = _native_field(shown, 'terminal') if isinstance(shown, dict) else None
            return False, rt, (reason if rt and _is_operator_close_pane(pane, terminal) else None)
        if shown.get('ok') is True and check_record and (
                _recorded_process_state(record) != 'gone'
                or (record.get('boot_id') == boot_id() and not _process_positively_dead(record['process'], proc=PROC))):
            pid = (record.get('process') or {}).get('pid')
            return False, rt, f'Recorded process {pid} is still running or could not be proved gone for {terminal}.'
        return True, rt, None

    def unused(terminal):
        pane_key = row.get('coordinator_pane_key')
        tab, sep, leaf = pane_key.partition(':') if isinstance(pane_key, str) else ('', '', '')
        if not sep or not tab or not leaf:
            return False, f'The Run record is missing coordinator_pane_key for closed holder {terminal}.'
        ok, holder_rt, why = closed(terminal, pane_key=pane_key, require_incarnation=False)
        if not ok or holder_rt != runtime:
            return False, why
        try:
            prove_tab_unused({'handle': terminal, 'tabId': tab, 'leafId': leaf}, None, proc=PROC)
        except RoleProblem as problem:
            return False, problem.message
        return True, None

    old = record['terminal']['handle']
    gone, runtime, why = closed(
        old, check_record=True, session=_analyst_record_session(record),
        worktree=record['terminal'].get('worktreePath'), **_closed_tab_facts(record['terminal']),
    )
    if not runtime or not gone:
        raise Refused('analyst_workspace_invalid',
                      detail=why or f'Orca did not prove the previous Analyst terminal {old} closed.')
    reply = adapter.orca('orchestration', 'run-show', '--id', record['run'], '--full')
    row = reply['result'].get('run') if reply.get('ok') and _reply_runtime(reply) == runtime else None
    retained = _role_run_binding(row, record['run'])
    if retained is None or not analyst_objective_matches(row.get('objective'), record['topic']):
        raise Refused('analyst_run_unknown')
    holder, generation = retained
    holder_why = None
    if generation < record['run_generation']:
        raise Refused('analyst_run_foreign', detail=(
            f"Run {record['run']} is held by terminal {holder}, which is not proved closed. Nothing was started."))
    if holder not in (None, old, handle):
        if settled:
            holder_ok, holder_why = unused(holder)
        else:
            holder_ok = False
        if not holder_ok:
            raise Refused('analyst_run_foreign', detail=(
                holder_why
                or f"Run {record['run']} is held by terminal {holder}, which is not proved closed. Nothing was started."))

    reply = adapter.orca('orchestration', 'run-current', '--full')
    if not reply.get('ok') or _reply_runtime(reply) != runtime or 'run' not in reply['result']:
        raise Refused('analyst_run_unknown')
    row = reply['result']['run']
    bound = analyst_run_binding(row, handle, record['topic']) if isinstance(row, dict) else None
    if holder == handle and bound == (record['run'], generation):
        return bound
    if row is not None or holder == handle:
        raise Refused('analyst_run_foreign')

    # Use the new pane's own context. The write's reply may be lost, so read back on any outcome.
    adapter.orca('orchestration', 'run-use', '--id', record['run'], write=True)
    reply = adapter.orca('orchestration', 'run-current', '--full')
    row = reply['result'].get('run') if reply.get('ok') and _reply_runtime(reply) == runtime else None
    bound = analyst_run_binding(row, handle, record['topic']) if isinstance(row, dict) else None
    if bound is None or bound[0] != record['run'] or bound[1] <= generation:
        raise Refused('analyst_run_unknown', detail='Orca did not confirm the Analyst Run handoff to this terminal.')
    return bound


def _check_cross_workspace_repo_task_claims(workspace_id, *, repo, task):
    """Refuse admitting a second distinct folder workspace claiming the same active (repo, task) evidence directory."""
    from om_roles_thin import read_status_entry, status_directory

    own_ws_key = _workspace_status_key(workspace_id)
    parent_path = _analyst_workspace_status_dir(workspace_id).parent
    try:
        parent_fd = status_directory(parent_path, create=False)
    except (OSError, ValueError):
        raise Refused(
            'analyst_workspace_invalid',
            detail='Could not inspect sibling Analyst folder workspaces for evidence-directory conflicts.',
        ) from None
    try:
        try:
            entries = sorted(name for name in os.listdir(parent_fd) if name.startswith('ws-') and name != own_ws_key)
        except OSError:
            raise Refused(
                'analyst_workspace_invalid',
                detail='Could not list sibling Analyst folder workspaces for evidence-directory conflicts.',
            ) from None
        expected_ev = f'analysts/{task}'
        for entry in entries:
            sib_fd = None
            try:
                sib_fd = os.open(entry, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent_fd)
                sib_names = sorted(name for name in os.listdir(sib_fd) if name.endswith('.analyst'))
            except OSError:
                raise Refused(
                    'analyst_workspace_invalid',
                    detail='Could not inspect a sibling Analyst folder workspace record; refusing ambiguous admission.',
                ) from None
            try:
                for fname in sib_names:
                    try:
                        rec = read_status_entry(sib_fd, fname)
                    except (OSError, ValueError):
                        raise Refused(
                            'analyst_workspace_invalid',
                            detail='A sibling Analyst folder workspace contains an unreadable record; refusing ambiguous admission.',
                        ) from None
                    if not isinstance(rec, dict):
                        raise Refused(
                            'analyst_workspace_invalid',
                            detail='A sibling Analyst folder workspace contains a malformed record; refusing ambiguous admission.',
                        )
                    sib_repo = rec.get('studied_repo')
                    sib_task = rec.get('task_slug')
                    sib_ev = rec.get('evidence_dir')
                    if (not isinstance(sib_repo, str) or not sib_repo
                            or not isinstance(sib_task, str) or not sib_task
                            or sib_ev != f'analysts/{sib_task}'):
                        raise Refused(
                            'analyst_workspace_invalid',
                            detail='A sibling Analyst folder workspace record lacks valid studied_repo/task_slug/evidence_dir; refusing ambiguous admission.',
                        )
                    if sib_repo == repo and (sib_task == task or sib_ev == expected_ev):
                        if _recorded_process_state(rec) != 'gone':
                            raise Refused(
                                'analyst_workspace_invalid',
                                detail=(f'Another Analyst folder workspace already holds an active or unresolved '
                                        f'claim on {repo} · {task} (evidence_dir={expected_ev}).'),
                            )
            finally:
                if sib_fd is not None:
                    os.close(sib_fd)
    finally:
        os.close(parent_fd)


def _folder_project_id_from_selector(workspace_selector, worktree, workspace_instance_id):
    if (not isinstance(workspace_selector, str)
            or not workspace_selector.startswith('id:')
            or not _valid_instance_id(workspace_instance_id)):
        return None
    raw = workspace_selector[3:]
    suffix = f'::{worktree}::workspace:{workspace_instance_id}'
    if not raw.endswith(suffix):
        return None
    project_id = raw[:-len(suffix)]
    return project_id if _valid_project_id(project_id) else None


def _row_is_ambiguous_folder_problem(row, *, obj_id, wt_str, folder_mode, expected_repo_ns=None):
    if not row.problem:
        return False
    if row.objective == obj_id or row.worktree == wt_str:
        return True
    if expected_repo_ns is not None and row.repository == expected_repo_ns:
        return True
    if folder_mode and (str(row.objective or '').startswith('analyst-') or '--' not in str(row.repository or '')):
        return True
    return False


def _read_sibling_folder_binding(row, *, worktree, project_id, pod_state_home, conflict_code):
    """Read and strictly validate a same-ROOT sibling objective's native folder binding without scoped Pod CLI."""
    import om_pod_reads

    reader = getattr(om_pod_reads, 'read_folder_objective_binding', None)
    if not callable(reader):
        raise Refused(
            conflict_code,
            detail=(f"Could not read native Pod folder binding for shared-ROOT sibling objective "
                    f"{row.objective}; om_pod_reads.read_folder_objective_binding is unavailable."),
        )
    try:
        binding = reader(
            row.repository,
            row.objective,
            expected_worktree=worktree,
            expected_run=row.run,
            state_home=pod_state_home,
        )
    except (om_pod_reads.Problem, OSError, ValueError, TypeError):
        raise Refused(
            conflict_code,
            detail=(f"Could not prove native Pod folder binding for shared-ROOT sibling objective "
                    f"{row.objective}; refusing ambiguous workspace admission."),
        ) from None
    if not isinstance(binding, dict):
        raise Refused(
            conflict_code,
            detail=f"Shared-ROOT sibling Pod objective {row.objective} returned invalid binding; refusing admission.",
        )
    d_ws_id = binding.get('workspace_id')
    d_ws_inst = binding.get('workspace_instance_id')
    if (binding.get('objective') != row.objective
            or binding.get('run') != row.run
            or binding.get('workspace_kind') != 'folder'
            or not isinstance(d_ws_id, str) or not d_ws_id
            or not _valid_instance_id(d_ws_inst)):
        raise Refused(
            conflict_code,
            detail=f"Shared-ROOT sibling Pod objective {row.objective} lacks valid folder workspace binding; refusing admission.",
        )
    expected_nonroot = 'id:' + _expected_folder_worktree_id(project_id, worktree, d_ws_inst)
    expected_root = f'id:{project_id}::{worktree}'
    if d_ws_id not in (expected_nonroot, expected_root):
        raise Refused(
            conflict_code,
            detail=(f"Shared-ROOT sibling Pod objective {row.objective} workspace selector {d_ws_id!r} "
                    f"does not match canonical folder workspace/instance identity; refusing admission."),
        )
    return binding


def _inspect_root_pod_objectives(worktree, existing_rows, *, workspace_selector, workspace_instance_id,
                                 own_obj_id, own_run_id, pod_runner, conflict_code='analyst_workspace_invalid',
                                 native=None, repo=None, task=None, pod_state_home=None,
                                 analysts_project_id=None):
    """Disambiguate sibling Pod objectives sharing ROOT via native folder bindings (never scoped CLI on siblings).

    Retains narrow scoped CLI proof (`pod status --objective <own> --json`) only for this seat's
    exact `(own_obj_id, own_run_id)` objective. Same-ROOT sibling candidates in the exact Analysts
    project namespace (`folder-<native repo id>`) are resolved via
    `om_pod_reads.read_folder_objective_binding` (passing `pod_state_home`), failing closed on any
    missing, unreadable, malformed, foreign same-root, corrupt namespace, or workspace/instance conflict.
    """
    wt_str = str(worktree)
    if not wt_str.startswith('/') or wt_str.startswith('//') or wt_str == '/' or os.path.normpath(wt_str) != wt_str:
        raise Refused(conflict_code, detail='Analysts ROOT worktree path is not canonical.')
    project_id = _folder_project_id_from_selector(workspace_selector, wt_str, workspace_instance_id)
    if project_id is None or (analysts_project_id is not None and analysts_project_id != project_id):
        raise Refused(conflict_code, detail='Folder workspace selector does not match canonical Analysts project identity.')
    expected_repo_ns = f'folder-{project_id}'

    own_row = None
    own_detail = None
    own_topic = analyst_folder_display(repo, task) if (repo is not None and task is not None) else None
    for row in existing_rows:
        if _row_is_ambiguous_folder_problem(
            row, obj_id=own_obj_id, wt_str=wt_str, folder_mode=True, expected_repo_ns=expected_repo_ns,
        ):
            raise Refused(
                conflict_code,
                detail=f"Pod objective {row.objective} is unreadable ({row.problem}); inspect `pod status --all --json`.",
            )
        if row.problem is not None:
            continue
        if row.worktree != wt_str:
            if row.repository == expected_repo_ns:
                raise Refused(
                    conflict_code,
                    detail=(f"Pod objective {row.objective} in {expected_repo_ns} points to non-ROOT worktree; "
                            f"refusing ambiguous workspace admission."),
                )
            continue
        if row.repository != expected_repo_ns:
            raise Refused(
                conflict_code,
                detail=(f"Shared-ROOT Pod objective {row.objective} belongs to foreign repository "
                        f"{row.repository!r} (expected {expected_repo_ns!r}); refusing ambiguous workspace admission."),
            )
        if row.branch is not None or row.pr is not None or row.target != 'none':
            raise Refused(
                conflict_code,
                detail=(f"Shared-ROOT Pod objective {row.objective} lacks folder no-delivery listing metadata "
                        f"(branch=null, pr=null, target='none'); refusing ambiguous workspace admission."),
            )
        if own_obj_id is not None and own_run_id is not None and row.objective == own_obj_id and row.run == own_run_id:
            try:
                detail = pod_runner(['status', '--objective', row.objective, '--json'], cwd=worktree)
            except (OSError, ValueError, Refused, subprocess.TimeoutExpired):
                raise Refused(
                    conflict_code,
                    detail=f"Could not inspect scoped Pod detail for own objective {row.objective}; refusing ambiguous workspace admission.",
                ) from None
            try:
                _verify_pod_folder_objective(
                    detail, obj_id=own_obj_id, worktree=wt_str, run_id=own_run_id,
                    workspace_selector=workspace_selector, workspace_instance_id=workspace_instance_id,
                )
            except Refused as exc:
                raise Refused(conflict_code, detail=exc.detail) from None
            _verify_persisted_folder_objective_binding(
                repository=expected_repo_ns,
                obj_id=own_obj_id,
                worktree=wt_str,
                run_id=own_run_id,
                workspace_selector=workspace_selector,
                workspace_instance_id=workspace_instance_id,
                pod_state_home=pod_state_home,
                refusal_code=conflict_code,
            )
            if own_row is not None:
                raise Refused(conflict_code)
            own_row = row
            own_detail = detail
            continue

        if (own_obj_id is not None and row.objective == own_obj_id) or (own_run_id is not None and row.run == own_run_id):
            raise Refused(
                conflict_code,
                detail=(f"Shared-ROOT Pod objective {row.objective} (run={row.run}) conflicts with this seat's "
                        f"expected objective/Run binding; refusing ambiguous workspace admission."),
            )

        sib_binding = _read_sibling_folder_binding(
            row, worktree=wt_str, project_id=project_id,
            pod_state_home=pod_state_home, conflict_code=conflict_code,
        )
        d_ws_id = sib_binding['workspace_id']
        d_ws_inst = sib_binding['workspace_instance_id']
        if d_ws_id == workspace_selector or d_ws_inst == workspace_instance_id:
            raise Refused(
                conflict_code,
                detail=(f"Folder workspace {workspace_selector} is already bound to open Pod objective "
                        f"{row.objective} (run={row.run}); create a separate non-root workspace for a second Analyst."),
            )
        if own_topic is not None:
            for label_field in ('source', 'text'):
                val = sib_binding.get(label_field)
                if isinstance(val, str) and analyst_objective_matches(val, own_topic):
                    raise Refused(
                        conflict_code,
                        detail=(f"Another Analyst folder workspace ({d_ws_id}) already holds open Pod objective "
                                f"{row.objective} for {own_topic}; refusing duplicate evidence-directory claim."),
                    )
    return own_row, own_detail


def open_analyst_objective(worktree, run_id, topic, *, binding=None, run_binding=None,
                           task=None, workspace_id=None, workspace_selector=None,
                           workspace_instance_id=None, pod_runner=_run_pod, pod_state_home=None,
                           allow_create=True, objective_binding=None):
    """Open or reuse the Analyst's no-delivery Pod objective bound to its exact workspace and Run."""
    is_folder = _is_analysts_root_path(worktree)
    folder_mode = is_folder or workspace_selector is not None or workspace_instance_id is not None
    id_binding = objective_binding if objective_binding is not None else binding
    if folder_mode:
        if (not isinstance(task, str) or not task
                or not isinstance(workspace_selector, str) or not workspace_selector
                or not _valid_instance_id(workspace_instance_id)):
            raise Refused('analyst_workspace_invalid')
        raw_ws_id = workspace_id if isinstance(workspace_id, str) and workspace_id else (
            binding.get('worktreeId') if isinstance(binding, dict) else None
        )
        obj_id = (analyst_objective_id(worktree, id_binding, run_id, task=task, workspace_id=raw_ws_id)
                  if id_binding is not None else f'analyst-{task}')
    else:
        _, legacy_task = direct_worktree(worktree)
        obj_id = analyst_objective_id(worktree, id_binding, run_id, task=legacy_task) if id_binding is not None else f'analyst-{legacy_task}'
    wt_str = str(worktree)

    existing_rows = _list_pod_objectives(worktree, pod_runner)
    if folder_mode:
        own_row, own_detail = _inspect_root_pod_objectives(
            worktree, existing_rows,
            workspace_selector=workspace_selector,
            workspace_instance_id=workspace_instance_id,
            own_obj_id=obj_id, own_run_id=run_id,
            pod_runner=pod_runner,
            conflict_code='analyst_pod_open_failed',
            pod_state_home=pod_state_home,
        )
    else:
        own_row, own_detail = None, None
        for row in existing_rows:
            if row.problem and (row.objective == obj_id or row.worktree == wt_str):
                raise Refused(
                    'analyst_pod_open_failed',
                    detail=f"Pod objective {row.objective} is unreadable ({row.problem}); inspect `pod status --all --json`.",
                )

    run_matches = [row for row in existing_rows if row.problem is None and row.run == run_id]
    obj_matches = [row for row in existing_rows if row.problem is None and row.objective == obj_id]
    if run_matches or obj_matches:
        if (len(run_matches) == 1 and run_matches[0].worktree == wt_str
                and run_matches[0].objective == obj_id
                and (not obj_matches or obj_matches == run_matches)):
            row = run_matches[0]
            if folder_mode:
                project_id = _folder_project_id_from_selector(workspace_selector, wt_str, workspace_instance_id)
                if project_id is None:
                    raise Refused('analyst_pod_open_failed')
                expected_repo_ns = f'folder-{project_id}'
                if (row.repository != expected_repo_ns
                        or row.branch is not None or row.pr is not None or row.target != 'none'):
                    raise Refused('analyst_pod_open_failed')
                detail = own_detail
                if detail is None:
                    try:
                        detail = pod_runner(['status', '--objective', obj_id, '--json'], cwd=worktree)
                    except (OSError, ValueError, Refused, subprocess.TimeoutExpired):
                        raise Refused('analyst_pod_open_failed') from None
                _verify_pod_folder_objective(
                    detail, obj_id=obj_id, worktree=wt_str, run_id=run_id,
                    workspace_selector=workspace_selector, workspace_instance_id=workspace_instance_id,
                )
                if own_detail is None:
                    _verify_persisted_folder_objective_binding(
                        repository=expected_repo_ns,
                        obj_id=obj_id,
                        worktree=wt_str,
                        run_id=run_id,
                        workspace_selector=workspace_selector,
                        workspace_instance_id=workspace_instance_id,
                        pod_state_home=pod_state_home,
                        refusal_code='analyst_pod_open_failed',
                    )
                return {'objective': row.objective, 'run': run_id, 'state': 'open',
                        'delivery': 'none', 'worktree': wt_str,
                        'workspace_id': workspace_selector,
                        'workspace_instance_id': workspace_instance_id,
                        'workspace_kind': 'folder', 'reused': True}
            _verify_pod_no_delivery_proof(row, worktree=wt_str, run_id=run_id, state_home=pod_state_home)
            return {'objective': row.objective, 'run': run_id, 'state': 'open',
                    'delivery': 'none', 'worktree': wt_str, 'reused': True}
        conflict_ids = sorted({str(r.objective or '?') for r in (*run_matches, *obj_matches)})
        raise Refused(
            'analyst_pod_open_failed',
            detail=(f"Existing open Pod objective(s) {', '.join(conflict_ids)} do not match this seat's "
                    f"exact no-delivery binding; inspect `pod status --all --json` before retrying."),
        )

    if not allow_create:
        raise Refused(
            'analyst_pod_open_failed',
            detail=f"Restart recovery refused: expected Pod objective {obj_id} is not open; refusing duplicate `pod open`.",
        )

    try:
        reply = pod_runner(
            ['open', '--no-delivery', '--run', run_id, '--objective', obj_id, '--seat',
             '--text', ANALYST_LABEL + topic, '--json'],
            cwd=worktree,
        )
    except (OSError, ValueError, Refused, subprocess.TimeoutExpired) as exc:
        detail = exc.detail if isinstance(exc, Refused) else None
        try:
            after = _list_pod_objectives(worktree, pod_runner)
            found = [r.objective for r in after if r.objective == obj_id or r.run == run_id]
            if found:
                detail = (f"Pod open outcome was uncertain and objective(s) {', '.join(str(x) for x in found)} "
                          f"now appear in `pod status --all --json`; verify delivery=none before reusing.")
        except Refused:
            pass
        raise Refused('analyst_pod_open_failed', detail=detail) from None

    if folder_mode:
        _verify_pod_folder_objective(
            reply, obj_id=obj_id, worktree=wt_str, run_id=run_id,
            workspace_selector=workspace_selector, workspace_instance_id=workspace_instance_id,
        )
    elif (not isinstance(reply, dict) or reply.get('objective') != obj_id
            or reply.get('run') != run_id or reply.get('state') != 'open'):
        raise Refused('analyst_pod_open_failed')

    verified_rows = _list_pod_objectives(worktree, pod_runner)
    expected_repo_ns = None
    if folder_mode:
        project_id = _folder_project_id_from_selector(workspace_selector, wt_str, workspace_instance_id)
        if project_id is None:
            raise Refused('analyst_pod_open_failed')
        expected_repo_ns = f'folder-{project_id}'
    confirmed = [
        row for row in verified_rows
        if row.problem is None
        and row.objective == obj_id
        and row.worktree == wt_str
        and row.run == run_id
        and (not folder_mode or (
            row.repository == expected_repo_ns
            and row.branch is None and row.pr is None and row.target == 'none'
        ))
    ]
    if len(confirmed) != 1:
        raise Refused(
            'analyst_pod_open_failed',
            detail=f"Pod open returned {obj_id}, but `pod status --all --json` did not prove exact workspace/run binding.",
        )
    if folder_mode:
        try:
            detail = pod_runner(['status', '--objective', obj_id, '--json'], cwd=worktree)
        except (OSError, ValueError, Refused, subprocess.TimeoutExpired):
            raise Refused('analyst_pod_open_failed') from None
        _verify_pod_folder_objective(
            detail, obj_id=obj_id, worktree=wt_str, run_id=run_id,
            workspace_selector=workspace_selector, workspace_instance_id=workspace_instance_id,
        )
        _verify_persisted_folder_objective_binding(
            repository=expected_repo_ns,
            obj_id=obj_id,
            worktree=wt_str,
            run_id=run_id,
            workspace_selector=workspace_selector,
            workspace_instance_id=workspace_instance_id,
            pod_state_home=pod_state_home,
            refusal_code='analyst_pod_open_failed',
        )
        return {'objective': obj_id, 'run': run_id, 'state': 'open', 'delivery': 'none',
                'worktree': wt_str, 'workspace_id': workspace_selector,
                'workspace_instance_id': workspace_instance_id, 'workspace_kind': 'folder'}
    _verify_pod_no_delivery_proof(confirmed[0], worktree=wt_str, run_id=run_id, state_home=pod_state_home)
    return {'objective': obj_id, 'run': run_id, 'state': 'open', 'delivery': 'none', 'worktree': wt_str}


def _analyst_launch_record(binding, process, route, projection, fp, *, dispatcher_role,
                           analyst_scope, run_binding, objective_id, topic_title, origin_terminal=None):
    record = {
        'role': 'analyst',
        'workspace_kind': 'folder',
        'analysts_project_id': fp['analysts_project_id'],
        'workspace_id': fp['workspace_id'],
        'workspace_instance_id': fp['workspace_instance_id'],
        'workspace_selector': fp['workspace_selector'],
        'studied_repo': fp['project'],
        'task_slug': fp['task'],
        'parent': f"folder:{fp['analysts_project_id']}",
        'placement': fp['placement'],
        'topic': fp['topic'],
        'route': route,
        'projection': projection,
        'terminal': binding,
        'process': process,
        'boot_id': boot_id(),
        'dispatcher_role': dispatcher_role,
        'run': run_binding[0],
        'run_generation': run_binding[1],
        'objective': objective_id,
        'evidence_dir': f"analysts/{fp['task']}",
    }
    if origin_terminal is not None:
        record['origin_terminal'] = origin_terminal
    if analyst_scope is not None:
        record['analyst_scope'] = analyst_scope
        record['requested_by'] = dispatcher_role
    if topic_title is not None:
        record['topic_title'] = topic_title
    recorded_session = _analyst_record_session({'projection': projection})
    if recorded_session is not None:
        record['provider_session'] = recorded_session
    return record


def _resolve_analyst_projection(projection, fp):
    if not callable(projection):
        return projection
    try:
        return projection(fp['project'], fp['task'])
    except TypeError:
        return projection()


def write_analyst_launch(path, binding, process, route, projection, native, *,
                         dispatcher_role='director', analyst_scope=None, run_binding=None,
                         objective_id=None, evidence_dir=None, folder_placement=None,
                         repo=None, task=None, topic_title=None, previous_topic_title=None,
                         origin_terminal=None, replace_name=None, lock_dir_fd=None):
    from om_admin_store import canonical
    from om_redact import credential_literals
    from om_roles_thin import RUN, write_status_file

    fp = (folder_placement if folder_placement is not None
          else analyst_folder_placement(native, binding, repo=repo, task=task))
    if (not isinstance(run_binding, tuple) or len(run_binding) != 2
            or not isinstance(run_binding[0], str) or not RUN.fullmatch(run_binding[0])
            or type(run_binding[1]) is not int or run_binding[1] <= 0):
        raise Refused('analyst_run_unknown')
    if not _valid_objective_id(objective_id):
        raise Refused('analyst_pod_open_failed')
    if evidence_dir != f"analysts/{fp['task']}":
        raise Refused('analyst_workspace_invalid')
    if topic_title is not None and not valid_analyst_topic_title(topic_title):
        raise Refused('analyst_topic_refused')
    record = _analyst_launch_record(
        binding, process, route, projection, fp, dispatcher_role=dispatcher_role,
        analyst_scope=analyst_scope, run_binding=run_binding, objective_id=objective_id,
        topic_title=topic_title, origin_terminal=origin_terminal,
    )
    analyst_evidence_path(binding['worktreePath'], evidence_dir, project=fp['project'])
    payload = canonical(record)
    if topic_title is None and valid_analyst_topic_title(previous_topic_title):
        inherited = canonical(dict(record, topic_title=previous_topic_title))
        if len(inherited) <= _FOLDER_STATUS_MAX_BYTES and not credential_literals(inherited.decode()):
            payload = inherited
    if len(payload) > _FOLDER_STATUS_MAX_BYTES or credential_literals(payload.decode()):
        raise Refused('analyst_topic_refused')
    if replace_name is None:
        write_status_file(path, payload)
    else:
        _write_owner_analyst_record(path.parent, path.name, payload, remove_name=replace_name,
                                    lock_dir_fd=lock_dir_fd)
    return fp['topic']


def _has_validated_bound_folder_record(binding, fp, repo, task):
    """Return True only when an existing `.analyst` record for this exact workspace/terminal validates against (repo, task)."""
    from om_roles_thin import read_status_file

    try:
        path = analyst_status_path(binding['worktreePath'], binding['handle'], workspace_id=fp['workspace_id'])
        existing = read_status_file(path)
    except (OSError, ValueError, Refused):
        return False
    if not isinstance(existing, dict) or existing.get('terminal') != binding:
        return False
    return _valid_folder_analyst_record(existing, binding=binding, fp=fp) == (repo, task)


def record_analyst_launch(worktree, route, projection, *, dispatcher_role='director',
                          analyst_scope=DEFAULT_ANALYST_SCOPE, repo=None, task=None, topic_title=None,
                          native=None, pod_runner=_run_pod, pod_state_home=None, diagnostic=None,
                          recovery=None, replace_terminal=None, fence_ticket=None):
    """Validate Analysts folder placement, gate on Pod folder capability, refuse workspace/evidence reuse, bind Run/Pod, and persist."""
    if recovery is not None and replace_terminal is not None:
        raise Refused('analyst_workspace_invalid', detail='Choose one Analyst recovery mode.')
    if topic_title is not None and not valid_analyst_topic_title(topic_title):
        raise Refused('analyst_topic_refused')
    # 0. Typed shared-ROOT folder pre-gate BEFORE status-path, Claude projection, Orca, or Pod calls.
    if repo is None or task is None:
        raise Refused(
            'analyst_workspace_invalid',
            detail='Explicit validated `--repo` and `--task` are required for native Lab Analyst launch/relaunch.',
        )
    _require_analyst_folder(worktree, repo=repo, task=task)
    handle = os.environ.get('ORCA_TERMINAL_HANDLE')
    if not isinstance(handle, str) or not HANDLE.fullmatch(handle):
        raise Refused('analyst_terminal_unknown')
    if diagnostic is not None:
        diagnostic.update(stage='terminal', terminal_handle=handle)
    try:
        shown = _local_call(native, 'terminal', 'show', '--terminal', handle)
        term_raw = shown.get('terminal') if isinstance(shown, dict) else None
        if not isinstance(term_raw, dict):
            raise Refused('analyst_terminal_unknown')
        binding = analyst_terminal_binding(term_raw)
    except Refused:
        raise
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        raise Refused('analyst_terminal_unknown') from None
    process = identity(os.getpid())
    if (binding['handle'] != handle or binding['worktreePath'] != str(worktree)
            or not analyst_pane_matches(PROC / str(process['pid']), binding)):
        raise Refused('analyst_terminal_unknown')
    # 1. Verify permanent local Analysts folder project (by exact path) and exact non-root shared-ROOT workspace.
    if diagnostic is not None:
        diagnostic['stage'] = 'placement'
    fp = analyst_folder_placement(native, binding, repo=repo, task=task, allow_legacy_display=True)
    if diagnostic is not None:
        diagnostic.update(workspace=fp, terminal=binding, process=process)
    is_legacy_display = fp['workspace'].get('displayName') != fp['task']
    existing_receipt = (is_legacy_display or topic_title is not None) and _has_validated_bound_folder_record(
        binding, fp, fp['project'], fp['task'],
    )
    if is_legacy_display and not existing_receipt and recovery is None and replace_terminal is None:
        raise Refused(
            'analyst_workspace_invalid',
            detail=(
                'Legacy composite `<repo> · <task-slug>` workspace display is accepted only against '
                'an already validated bound `.analyst` record; use task-only `<task-slug>` for new workspaces.'
            ),
        )
    fresh_title_detail = ('Use --topic-title only on a fresh Lab Analyst launch. '
                          'For this relaunch, omit the option to keep the stored title.')
    if topic_title is not None and existing_receipt:
        raise Refused('analyst_topic_refused', detail=fresh_title_detail)
    topic = fp['topic']
    # 2. Gate on Pod's read-only folder no-delivery capability BEFORE lock/status/projection/Run/Pod mutations.
    if diagnostic is not None:
        diagnostic['stage'] = 'pod_config'
    require_pod_folder_support(worktree, pod_runner=pod_runner)
    if diagnostic is not None:
        diagnostic['stage'] = 'admission'
    # 3. Acquire per-workspace + per-(repo, task) exclusive admission locks & verify no live/ambiguous occupant
    #    or cross-workspace evidence-dir conflict exists BEFORE any Run creation, Pod open, or status-file mutation.
    with _analyst_workspace_lock(fp['workspace_id'], repo=fp['project'], task=fp['task']) as ws_dir_fd:
        prior = None
        resumed_session = None
        pending = _read_analyst_attempt(ws_dir_fd)
        if recovery == 'fence-in-place':
            from om_roles_thin import RoleProblem

            try:
                return _consume_analyst_fence(ws_dir_fd, pending, fence_ticket, fp, binding, process,
                                              route, dispatcher_role, analyst_scope, pod_state_home)
            except RoleProblem as exc:
                raise Refused(exc.code or 'analyst_workspace_invalid', detail=exc.message) from None
        retire_attempt = False
        if pending is not None and (recovery is None or pending.get('terminal') != binding):
            active = [name for name in os.listdir(ws_dir_fd) if name.endswith('.analyst')]
            if len(active) != 1:
                raise Refused('analyst_workspace_invalid', detail='An Analyst recovery is still pending in this workspace.')
            active_record, _ = _read_folder_status_entry(ws_dir_fd, active[0])
            if not _analyst_attempt_published(pending, active_record):
                raise Refused('analyst_workspace_invalid', detail='An Analyst recovery is still pending in this workspace.')
            pending = None
            retire_attempt = True
        if recovery is None:
            recovery_record = _check_workspace_records_unoccupied(
                ws_dir_fd, fp, binding, replace_terminal=replace_terminal,
            )
        else:
            from om_admin_store import canonical

            recovery_record = None
            names = [name for name in os.listdir(ws_dir_fd) if name.endswith('.analyst')]
            if pending is not None:
                old_name = pending.get('receipt')
            else:
                old_name = names[0] if len(names) == 1 else None
            if not isinstance(old_name, str) or not re.fullmatch(r'[0-9a-f]{32}\.analyst', old_name):
                raise Refused('analyst_workspace_invalid', detail='Recovery requires exactly one former Analyst receipt.')
            archive = old_name + '.released'
            prior_name = old_name if old_name in names else archive
            prior, prior_raw = _read_folder_status_entry(ws_dir_fd, prior_name)
            old = prior.get('terminal')
            if (not _valid_terminal_binding_dict(old) or old['worktreePath'] != str(worktree)
                    or _valid_folder_analyst_record(prior, binding=old, fp=fp) is None
                    or old_name != analyst_status_path(worktree, old['handle'], workspace_id=fp['workspace_id']).name
                    or prior['objective'] != analyst_objective_id(
                        worktree, analyst_objective_binding(prior, old), prior['run'],
                        task=fp['task'], workspace_id=fp['workspace_id'],
                    )):
                raise Refused('analyst_workspace_invalid', detail='The receipt does not prove the exact former Analyst seat.')
            attempt = {'terminal': binding, 'receipt': old_name, 'prior': hashlib.sha256(prior_raw).hexdigest(),
                       'recovery': recovery, 'route': route, 'scope': analyst_scope, 'dispatcher': dispatcher_role}
            if pending is not None and {key: value for key, value in pending.items() if key != 'successor'} != attempt:
                raise Refused('analyst_workspace_invalid', detail='A different Analyst recovery is still pending.')
            path = analyst_status_path(worktree, handle, workspace_id=fp['workspace_id'])
            expected_name = old_name if prior_name == old_name else path.name
            if names and names != [expected_name]:
                raise Refused('analyst_workspace_invalid', detail='Multiple Analyst receipts make recovery ambiguous.')
            if prior_name == archive and names:
                active_record = _check_workspace_records_unoccupied(ws_dir_fd, fp, binding)
                if not _analyst_attempt_published(pending, active_record):
                    raise Refused('analyst_workspace_invalid', detail='The recovery successor receipt changed.')
            recovery_pane = _prove_analyst_recovery_pane(prior, term_raw, fp)
            _settled_analyst_predecessor(prior, fp, pod_runner, pod_state_home)
            if recovery == 'resume':
                if analyst_scope != prior.get('analyst_scope', DEFAULT_ANALYST_SCOPE):
                    raise Refused('analyst_workspace_invalid', detail='Resume requires the recorded Analyst scope.')
                resumed_session, projection = _analyst_resume_session(prior, fp, route)
        if recovery_record is not None and topic_title is not None:
            raise Refused('analyst_topic_refused', detail=fresh_title_detail)
        if is_legacy_display and recovery_record is None and prior is None:
            raise Refused(
                'analyst_workspace_invalid',
                detail=(
                    'Legacy composite `<repo> · <task-slug>` workspace display is accepted only against '
                    'an already validated bound `.analyst` record; use task-only `<task-slug>` for new workspaces.'
                ),
            )
        _check_cross_workspace_repo_task_claims(fp['workspace_id'], repo=fp['project'], task=fp['task'])
        # Read-only current-Run check so we can distinguish own exact recovery Run from workspace reuse BEFORE run-create.
        try:
            pre_run = _local_call(native, 'orchestration', 'run-current', '--full')
        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
            raise Refused('analyst_run_unknown') from None
        if not isinstance(pre_run, dict) or 'run' not in pre_run:
            raise Refused('analyst_run_unknown')
        pre_row = pre_run['run']
        pre_bound = None
        if pre_row is not None:
            if not isinstance(pre_row, dict):
                raise Refused('analyst_run_unknown')
            pre_bound = analyst_run_binding(pre_row, handle, topic)
            if pre_bound is None:
                raise Refused('analyst_run_foreign' if pre_row.get('id') else 'analyst_run_unknown')
        existing_run_id = pre_bound[0] if pre_bound is not None else None
        if prior is not None and existing_run_id not in (None, prior['run']):
            raise Refused('analyst_run_foreign', detail='Use a clean receiving pane after settling the old Analyst objective.')
        if replace_terminal is not None:
            if (recovery_record.get('dispatcher_role') != dispatcher_role
                    or recovery_record.get('analyst_scope', DEFAULT_ANALYST_SCOPE) != analyst_scope):
                raise Refused('analyst_workspace_invalid', detail='Use the recorded dispatcher and Analyst scope.')
            existing_run_id = recovery_record['run']
        elif recovery_record is not None:
            if pre_bound is None:
                raise Refused(
                    'analyst_workspace_invalid',
                    detail='Restart recovery requires the recorded live native Run to still be bound to this terminal.',
                )
            if (recovery_record['run'], recovery_record['run_generation']) != pre_bound:
                raise Refused(
                    'analyst_run_foreign',
                    detail='Restart recovery refused: current native Run/generation does not match the recorded Analyst seat.',
                )
        # Read-only Pod workspace-reuse & sibling (repo, task) check across shared-ROOT BEFORE run-create or pod open!
        pre_pod_rows = _list_pod_objectives(worktree, pod_runner)
        origin_terminal = recovery_record.get('origin_terminal') if recovery_record is not None else None
        obj_binding = analyst_objective_binding(recovery_record, binding) if recovery_record is not None else binding
        if replace_terminal is not None:
            old = recovery_record['terminal']
            origin_terminal = origin_terminal or {key: old[key] for key in ('handle', 'incarnationId')}
            obj_binding = origin_terminal
        own_expected_obj = (
            analyst_objective_id(worktree, obj_binding, existing_run_id, task=fp['task'], workspace_id=fp['workspace_id'])
            if existing_run_id is not None else None
        )
        if recovery_record is not None and recovery_record['objective'] != own_expected_obj:
            raise Refused(
                'analyst_workspace_invalid',
                detail='Restart recovery refused: recorded Pod objective does not match this seat.',
            )
        own_row, own_detail = _inspect_root_pod_objectives(
            worktree, pre_pod_rows,
            workspace_selector=fp['workspace_selector'],
            workspace_instance_id=fp['workspace_instance_id'],
            own_obj_id=own_expected_obj,
            own_run_id=existing_run_id,
            pod_runner=pod_runner,
            conflict_code='analyst_workspace_invalid',
            native=native,
            repo=fp['project'],
            task=fp['task'],
            pod_state_home=pod_state_home,
            analysts_project_id=fp['analysts_project_id'],
        )
        if recovery_record is not None:
            if (own_row is None or own_detail is None
                    or own_row.objective != recovery_record['objective']
                    or own_row.branch is not None or own_row.pr is not None or own_row.target != 'none'):
                raise Refused(
                    'analyst_workspace_invalid',
                    detail='Restart recovery refused: recorded Pod objective is not open and bound to this workspace.',
                )
            try:
                _verify_pod_folder_objective(
                    own_detail, obj_id=recovery_record['objective'], worktree=str(worktree),
                    run_id=existing_run_id, workspace_selector=fp['workspace_selector'],
                    workspace_instance_id=fp['workspace_instance_id'],
                )
            except Refused:
                raise Refused(
                    'analyst_workspace_invalid',
                    detail='Restart recovery refused: recorded Pod objective failed folder no-delivery verification.',
                ) from None
        path = analyst_status_path(worktree, handle, workspace_id=fp['workspace_id'])
        if topic_title is not None:
            from om_admin_store import canonical

            projection = _resolve_analyst_projection(projection, fp)
            # A fresh Run is not known yet. Reserve the largest Run ID and
            # generation that the receipt's validators can read.
            sized_run = pre_bound or ('run_' + '0' * 96, 10 ** _FOLDER_STATUS_INT_MAX_DIGITS - 1)
            sized_objective = analyst_objective_id(
                worktree, obj_binding, sized_run[0], task=fp['task'], workspace_id=fp['workspace_id'],
            )
            prospective = _analyst_launch_record(
                binding, process, route, projection, fp, dispatcher_role=dispatcher_role,
                analyst_scope=analyst_scope, run_binding=sized_run, objective_id=sized_objective,
                topic_title=topic_title, origin_terminal=origin_terminal,
            )
            if len(canonical(prospective)) > _FOLDER_STATUS_MAX_BYTES:
                raise Refused('analyst_topic_refused', detail=(
                    f'Use a shorter --topic-title to fit the {_FOLDER_STATUS_MAX_BYTES}-byte launch receipt.'
                ))
        if prior is not None and pending is None:
            _write_owner_analyst_record(
                path.parent, _ANALYST_RECOVERY_ATTEMPT, canonical(attempt), lock_dir_fd=ws_dir_fd,
            )
        # 4. Bind, create, or hand off the seat's exact local native Run. A recovered seat always keeps its own.
        if replace_terminal is None and prior is None:
            run_binding = ensure_analyst_run(native, binding, topic, expected=pre_bound)
        else:
            if diagnostic is not None:
                diagnostic['stage'] = 'run_handoff'
            run_binding = _take_analyst_replacement_run(
                prior or recovery_record, handle, adapter=_LocalOrcaAdapter(), settled=prior is not None,
            )
        # 5. Open a successor objective or reuse the exact retained folder objective.
        opened = open_analyst_objective(
            worktree, run_binding[0], topic,
            binding=binding, run_binding=run_binding,
            task=fp['task'], workspace_id=fp['workspace_id'],
            workspace_selector=fp['workspace_selector'],
            workspace_instance_id=fp['workspace_instance_id'],
            pod_runner=pod_runner, pod_state_home=pod_state_home,
            allow_create=(recovery_record is None),
            objective_binding=obj_binding,
        )
        if prior is not None:
            successor = {'run': run_binding[0], 'objective': opened['objective']}
            if pending is not None and pending.get('successor', successor) != successor:
                raise Refused('analyst_pod_open_failed', detail='The pending recovery names a different successor.')
            note = f"Recovered the Analyst seat from former objective {prior['objective']}."
            current = pod_runner(['status', '--objective', opened['objective'], '--json'], cwd=worktree)
            _verify_pod_folder_objective(
                current, obj_id=opened['objective'], worktree=worktree, run_id=run_binding[0],
                workspace_selector=fp['workspace_selector'], workspace_instance_id=fp['workspace_instance_id'],
            )
            if current.get('note') != note:
                if current.get('note') is not None:
                    raise Refused('analyst_pod_open_failed', detail='The successor objective already has a different note.')
                pod_runner(['record', '--objective', opened['objective'], '--note', note, '--json'], cwd=worktree)
                current = pod_runner(['status', '--objective', opened['objective'], '--json'], cwd=worktree)
                if current.get('note') != note:
                    raise Refused('analyst_pod_open_failed', detail='The successor objective did not confirm its predecessor note.')
        # 6. Re-verify exact connected pane, folder/Lab lineage metadata, and current Run/generation
        #    immediately before writing and provider exec.
        try:
            recheck_term = _local_call(native, 'terminal', 'show', '--terminal', handle)
            cur_term = recheck_term.get('terminal') if isinstance(recheck_term, dict) else None
            cur_binding = analyst_terminal_binding(cur_term) if isinstance(cur_term, dict) else None
        except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
            raise Refused('analyst_terminal_unknown') from None
        if cur_binding != binding or not analyst_pane_matches(PROC / str(process['pid']), cur_binding):
            raise Refused('analyst_terminal_unknown')
        cur_fp = analyst_folder_placement(
            native, cur_binding, repo=repo, task=task,
            allow_legacy_display=(recovery_record is not None or prior is not None),
        )
        if (cur_fp['analysts_project_id'] != fp['analysts_project_id']
                or cur_fp['workspace_id'] != fp['workspace_id']
                or cur_fp['workspace_instance_id'] != fp['workspace_instance_id']
                or cur_fp['workspace_selector'] != fp['workspace_selector']
                or cur_fp['lab_workspace_id'] != fp['lab_workspace_id']
                or cur_fp['lab_instance_id'] != fp['lab_instance_id']
                or cur_fp['project'] != fp['project']
                or cur_fp['task'] != fp['task']
                or cur_fp['topic'] != fp['topic']
                or cur_fp['placement'] != fp['placement']):
            raise Refused('analyst_workspace_invalid')
        try:
            cur_run_reply = _local_call(native, 'orchestration', 'run-current', '--full')
        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
            raise Refused('analyst_run_unknown') from None
        if not isinstance(cur_run_reply, dict) or not isinstance(cur_run_reply.get('run'), dict):
            raise Refused('analyst_run_unknown')
        cur_run = analyst_run_binding(cur_run_reply['run'], handle, topic)
        if cur_run != run_binding:
            raise Refused('analyst_run_foreign' if cur_run_reply['run'].get('id') else 'analyst_run_unknown')
        # 7. Persist the verified launch record and standard task-slug evidence_dir.
        if prior is not None:
            from om_manage import _RENAME_NOREPLACE, _renameat2

            if (_prove_analyst_recovery_pane(prior, cur_term, cur_fp) != recovery_pane
                    or _read_folder_status_entry(ws_dir_fd, prior_name)[1] != prior_raw):
                raise Refused('analyst_workspace_invalid', detail='The former seat or receiving pane changed during recovery.')
            _settled_analyst_predecessor(prior, cur_fp, pod_runner, pod_state_home)
            if recovery == 'resume' and _analyst_resume_session(prior, cur_fp, route) != (resumed_session, projection):
                raise Refused('analyst_workspace_invalid', detail='The recorded Claude conversation changed during recovery.')
            if prior_name == old_name:
                _renameat2(ws_dir_fd, old_name, archive, _RENAME_NOREPLACE)
                os.fsync(ws_dir_fd)
            _write_owner_analyst_record(
                path.parent, _ANALYST_RECOVERY_ATTEMPT, canonical(dict(attempt, successor=successor)),
                lock_dir_fd=ws_dir_fd,
            )
        elif retire_attempt:
            os.unlink(_ANALYST_RECOVERY_ATTEMPT, dir_fd=ws_dir_fd)
            os.fsync(ws_dir_fd)
        replace_name = (analyst_status_path(worktree, replace_terminal, workspace_id=fp['workspace_id']).name
                        if replace_terminal is not None else None)
        result = write_analyst_launch(
            path, cur_binding, process, route, _resolve_analyst_projection(projection, cur_fp), native,
            dispatcher_role=dispatcher_role,
            analyst_scope=analyst_scope,
            run_binding=cur_run,
            objective_id=opened['objective'],
            evidence_dir=f"analysts/{cur_fp['task']}",
            folder_placement=cur_fp,
            topic_title=topic_title,
            origin_terminal=origin_terminal,
            previous_topic_title=(prior or recovery_record or {}).get('topic_title'),
            replace_name=replace_name,
            lock_dir_fd=ws_dir_fd,
        )
        if prior is not None:
            from om_roles_thin import wake_waiting_mail

            left = wake_waiting_mail(_LocalOrcaAdapter(), cur_run[0], handle, cur_binding['incarnationId'])
            if left:
                print('warning: ' + left, file=sys.stderr)
            return result, resumed_session, projection
        return result


def valid_analyst_route(route, *, unconfirmed=False):
    from om_lead_tasks import excluded

    if not isinstance(route, dict) or route.keys() != {'agent', 'model', 'effort'}:
        return False
    agent, model, effort = (route[key] for key in ('agent', 'model', 'effort'))
    if unconfirmed and agent == 'codex' and model is None and effort is None:
        return True
    return (isinstance(model, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,99}', model) is not None
            and not excluded(agent, model) and effort in ('low', 'medium', 'high', 'xhigh', 'max'))


def analyst_run_binding(row, handle, topic=None):
    from om_roles_thin import RUN

    ident, generation, legacy = row.get('id'), row.get('consumer_generation'), row.get('legacy')
    if (row.get('coordinator_handle') == handle
            and (topic is None or analyst_objective_matches(row.get('objective'), topic))
            and isinstance(ident, str) and RUN.fullmatch(ident)
            and type(generation) is int and generation > 0
            and (legacy is False or type(legacy) is int and legacy == 0)):
        return ident, generation
    return None


def current_analyst_run(native, handle, *, topic=None):
    try:
        reply = _local_call(native, 'orchestration', 'run-current', '--full')
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        return None
    if not isinstance(reply, dict) or not isinstance(reply.get('run'), dict):
        return None
    return analyst_run_binding(reply['run'], handle, topic)


def codex_start_arguments(executable, model, effort, *, analyst=False, mcp=True):
    argv = [executable, '--model', model, '--config', f'model_reasoning_effort="{effort}"',
            '--config', 'tui.status_line=' + json.dumps(FOOTER)]
    if analyst or not mcp:
        argv += role_mcp_flags('analyst' if analyst else None, 'codex', mcp=False)
    return argv


def claude_mcp_flags(*, analyst=False, mcp=True, role=None):
    """Launch-layer MCP flags for Claude profiles and standing roles (FA-5/HQ-2/HQ-4)."""
    return role_mcp_flags('analyst' if analyst else role, 'claude', mcp=mcp)


def profile_launch_argv(agent, executable, model, effort, *, mcp=False, role=None, scope=None):
    """Build (argv, env_updates) for a Codex, Claude, or Antigravity profile launch (FA-5/FA-6/HQ-4).

    CE seats use their seat policy. Other callers supply the profile's MCP and scope declarations.
    """
    env_updates = {}
    resolved_scope = scope
    if resolved_scope is None:
        resolved_scope = 'full' if mcp else 'none'
    if resolved_scope in BROWSER_SCOPES:
        env_updates['OM_BROWSER_SCOPE'] = resolved_scope
    if isinstance(role, str) and role.strip():
        env_updates['OM_BROWSER_ROLE'] = role.strip().capitalize()
    if role in ROLE_BROWSER_POLICY:
        env_updates.update(role_browser_env(role))
    if agent == 'codex':
        if role in ROLE_BROWSER_POLICY:
            argv = [*codex_start_arguments(executable, model, effort), *role_mcp_flags(role, 'codex', mcp=mcp)]
        else:
            argv = codex_start_arguments(executable, model, effort, analyst=(role == 'analyst'), mcp=mcp)
        return argv, env_updates
    if agent == 'claude':
        argv = [executable, '--model', model, '--effort', effort,
                *claude_mcp_flags(analyst=(role == 'analyst'), mcp=mcp, role=role)]
        return argv, env_updates
    if agent in ('antigravity', 'agy'):
        from om_toolchain import AGY_NO_UPDATE
        key, value = AGY_NO_UPDATE.split('=', 1)
        env_updates[key] = value
        wired_model = model if model.endswith(f'-{effort}') else f'{model}-{effort}'
        return [executable, '--model', wired_model], env_updates
    raise Refused('provider_unknown')


def codex_runtime_paths(executable):
    """Resolve the launcher and the unique native binary in its own pinned package tree."""
    try:
        launcher = pathlib.Path(executable).resolve(strict=True)
        descriptor = os.open(launcher, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise Refused('codex_binary_unknown')
            if os.read(descriptor, 4) == b'\x7fELF':
                return launcher, launcher
        finally:
            os.close(descriptor)
        if (launcher.name != 'codex.js' or launcher.parent.name != 'bin'
                or launcher.parents[1].name != 'codex' or launcher.parents[2].name != '@openai'
                or launcher.parents[3].name != 'node_modules'):
            raise Refused('codex_binary_unknown')
        import om_agents
        vendors = om_agents.codex_vendor_binaries(launcher)
        if len(vendors) != 1:
            raise Refused('codex_binary_unknown')
        vendor = vendors[0]
        binary = vendor.resolve(strict=True)
        if not binary.is_relative_to(vendor.parents[3]) or not stat.S_ISREG(binary.stat().st_mode):
            raise Refused('codex_binary_unknown')
        return launcher, binary
    except (OSError, RuntimeError, IndexError):
        raise Refused('codex_binary_unknown') from None


def analyst_pane_matches(proc, terminal, *, unique=False):
    """Use only the Orca pane and terminal keys of the process's inherited environment."""
    with (proc / 'environ').open('rb') as stream:
        raw = stream.read(1048577)
    if len(raw) > 1048576:
        return False
    expected_handle = ('ORCA_TERMINAL_HANDLE=' + terminal['handle']).encode()
    expected_pane = ('ORCA_PANE_KEY=' + terminal['tabId'] + ':' + terminal['leafId']).encode()
    environ = raw.split(b'\0')
    if unique:
        return ([v for v in environ if v.startswith(b'ORCA_TERMINAL_HANDLE=')] == [expected_handle]
                and [v for v in environ if v.startswith(b'ORCA_PANE_KEY=')] == [expected_pane])
    return expected_handle in environ and expected_pane in environ


def analyst_provider_matches(process, terminal, agent, *, route=None, resume_session=None, unique_pane=False):
    """Verify the same application inherited this exact pane identity."""
    from om_roles_thin import provider_process

    pid = process['pid']
    proc = PROC / str(pid)
    if (identity(pid) != process or not analyst_pane_matches(proc, terminal, unique=unique_pane)
            or os.readlink(proc / 'cwd') != terminal['worktreePath']):
        return False
    if agent == 'claude':
        return provider_process(pid) == process
    return identity(pid) == process


def read_analyst_launch(terminal, placement, parent):
    """An Analyst is an exact local launch still alive in its recorded folder (or legacy worktree) workspace."""
    import om_core as c
    from om_roles_thin import RUN, identity as role_identity, read_status_file

    try:
        binding = analyst_terminal_binding(terminal)
        is_folder = _is_analysts_root_path(binding['worktreePath'])
        if is_folder:
            path = analyst_status_path(binding['worktreePath'], binding['handle'], workspace_id=binding['worktreeId'])
        else:
            project, task = direct_worktree(binding['worktreePath'])
            path = analyst_status_path(binding['worktreePath'], binding['handle'])
        record = read_status_file(path)
        if not isinstance(record, dict):
            return None
        route, projection, process = (record[key] for key in ('route', 'projection', 'process'))
        agent = route['agent']
        if is_folder:
            validated = _valid_folder_analyst_record(record, binding=binding)
            if validated is None:
                return None
            project, task = validated
        else:
            if record.get('workspace_kind') is not None:
                return None
            if 'evidence_dir' in record:
                analyst_evidence_path(binding['worktreePath'], record['evidence_dir'])
            if 'run' in record or 'run_generation' in record:
                if (not isinstance(record.get('run'), str) or not RUN.fullmatch(record['run'])
                        or type(record.get('run_generation')) is not int or record['run_generation'] <= 0):
                    return None
            if 'objective' in record:
                obj = record.get('objective')
                if not isinstance(obj, str) or not obj.strip() or len(obj) > 120 or not obj.isprintable():
                    return None
        if 'objective_delivery' in record and record.get('objective_delivery') != 'none':
            return None
        if record.get('dispatcher_role', 'director') not in ('director', 'lead'):
            return None
        if agent == 'claude':
            project_valid = (set(projection) == {'status_task', 'status_nonce'} and projection['status_task'] == task
                             and re.fullmatch(r'[0-9a-f]{32}', projection['status_nonce']))
        else:
            project_valid = projection == {}
        if (record['role'] == 'analyst' and valid_analyst_topic(record['topic']) and record['parent'] == parent
                and record['placement'] == placement and record['boot_id'] == boot_id() and record['terminal'] == binding
                and valid_analyst_route(route) and agent == terminal['agentIdentity']
                and project_valid and _identity(process) and analyst_provider_matches(process, binding, agent)):
            return record
    except (OSError, ValueError, KeyError, TypeError, Refused, RecursionError):
        pass
    return None


_COORDINATOR_BINDING_KEYS = frozenset({
    'handle', 'incarnationId', 'ptyId', 'worktreeId', 'worktreePath', 'tabId', 'leafId',
})
_COORDINATOR_RECORD_KEYS = frozenset({
    'schema', 'role', 'route', 'placement', 'terminal', 'pty', 'parent', 'process', 'executable', 'boot_id', 'nonce',
})


def valid_coordinator_route(route):
    import om_agents
    from om_lead_tasks import excluded

    if not isinstance(route, dict) or route.keys() != {'agent', 'model', 'effort'}:
        return False
    agent, model, effort = route['agent'], route['model'], route['effort']
    return (isinstance(agent, str) and om_agents.normalize(agent) == agent and om_agents.is_agent(agent)
            and isinstance(model, str) and len(model) <= COORDINATOR_DISPLAY_MODEL_MAX
            and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,99}', model) is not None
            and not excluded(agent, model) and effort in ('low', 'medium', 'high', 'xhigh', 'max'))


def coordinator_terminal_binding(terminal):
    """Extract exact live local Coordinator terminal binding via `analyst_terminal_binding` plus `ptyId`."""
    if not isinstance(terminal, dict):
        raise Refused('terminal_unknown')
    try:
        values = analyst_terminal_binding(terminal)
    except Refused:
        raise Refused('terminal_unknown') from None
    pty_id = terminal.get('ptyId')
    if not HANDLE.fullmatch(values['handle']) or not isinstance(pty_id, str) or not pty_id:
        raise Refused('terminal_unknown')
    return dict(values, ptyId=pty_id)


def coordinator_workspace(terminal, inventory):
    """Join a Coordinator's local non-main worktree and its exact native parent generation via `analyst_workspace`."""
    return analyst_workspace(terminal, inventory, None, allow_main_parent=True)


def _valid_coordinator_executable(value):
    return (isinstance(value, str) and 1 < len(value) <= 512 and os.path.isabs(value)
            and '\0' not in value and value.isprintable() and os.path.normpath(value) == value)


def _valid_coordinator_placement(placement):
    if not isinstance(placement, list) or len(placement) != 3 or not isinstance(placement[0], str) or not placement[0]:
        return False
    _, parent_id, parent_inst = placement
    return (parent_id is None and parent_inst is None
            or isinstance(parent_id, str) and bool(parent_id) and isinstance(parent_inst, str) and bool(parent_inst))


def valid_coordinator_binding(binding):
    return (isinstance(binding, dict) and binding.keys() == _COORDINATOR_BINDING_KEYS
            and all(isinstance(value, str) and bool(value) for value in binding.values())
            and HANDLE.fullmatch(binding['handle']) is not None)


def _is_owner_words_redirect(judged):
    import om_agents

    match = _OWNER_WORDS_REDIRECT_RE.fullmatch(judged)
    if match is None:
        return False
    return om_agents.normalize(match.group(1)) != om_agents.normalize(match.group(2))


def _normalize_owner_words(value):
    """Normalize and validate bounded non-empty, printable, non-secret, non-refusal owner words."""
    from om_redact import credential_literals

    if not isinstance(value, str) or '\0' in value:
        return None
    cleaned = ' '.join(value.split())
    if not cleaned or len(cleaned) > COORDINATOR_OWNER_WORDS_MAX or not cleaned.isprintable():
        return None
    if credential_literals(cleaned):
        return None
    judged = _OWNER_FACT_RE.sub('', cleaned).lstrip(' .,;!')
    if _OWNER_WORDS_REFUSAL_RE.search(judged) is not None and not _is_owner_words_redirect(judged):
        return None
    return cleaned


def _valid_coordinator_route_switch(value):
    from om_owner_requests import IDENT
    from om_pod_reads import RUN

    if not isinstance(value, dict) or not set(value).issubset(_COORDINATOR_ROUTE_SWITCH_KEYS):
        return False
    if value.get('reason') not in _COORDINATOR_ROUTE_SWITCH_REASONS:
        return False
    if type(value.get('in_chain')) is not bool:
        return False
    if value.get('reserved_tier') not in ('standard', 'complex'):
        return False
    lead_run = value.get('lead_run')
    if not isinstance(lead_run, str) or RUN.fullmatch(lead_run) is None:
        return False
    card = value.get('owner_card')
    words = value.get('owner_words')
    if card is not None and words is not None:
        return False
    if card is not None and (not isinstance(card, str) or IDENT.fullmatch(card) is None):
        return False
    if words is not None and _normalize_owner_words(words) != words:
        return False
    if not value['in_chain'] and card is None and words is None:
        return False
    return True


def _valid_coordinator_objective(value) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= 128
            and value == value.strip() and value.isprintable()
            and not any(ch.isspace() for ch in value))


def _valid_coordinator_run(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r'run_[A-Za-z0-9_-]{1,96}', value) is not None


def _valid_coordinator_record(record):
    from om_owner_requests import IDENT
    from om_roles_thin import coordinator_route_tiers

    if not isinstance(record, dict):
        return False
    schema = record.get('schema')
    if schema == COORDINATOR_RECORD_SCHEMA:
        keys = _COORDINATOR_RECORD_KEYS | {'exception_card'}
        allowed_optional = {'tier', 'route_switch', 'reserved_tier', 'provider_session', 'objective', 'run', 'lead_run'}
        if not keys.issubset(record.keys()) or not (set(record.keys()) - keys).issubset(allowed_optional):
            return False
        if 'tier' in record and record['tier'] not in coordinator_route_tiers(record.get('route'), recorded=True):
            return False
        if 'route_switch' in record and not _valid_coordinator_route_switch(record['route_switch']):
            return False
        if 'reserved_tier' in record:
            if record['reserved_tier'] not in ('standard', 'complex'):
                return False
            if 'route_switch' in record and record['reserved_tier'] != record['route_switch']['reserved_tier']:
                return False
        if 'provider_session' in record and (
                not isinstance(record['provider_session'], str)
                or UUID.fullmatch(record['provider_session']) is None):
            return False
        if 'objective' in record and not _valid_coordinator_objective(record['objective']):
            return False
        if any(key in record and not _valid_coordinator_run(record[key]) for key in ('run', 'lead_run')):
            return False
        card = record['exception_card']
        if card is not None and (not isinstance(card, str) or not IDENT.fullmatch(card)):
            return False
    elif schema != LEGACY_COORDINATOR_RECORD_SCHEMA or record.keys() != _COORDINATOR_RECORD_KEYS:
        return False
    route, term, pty = record['route'], record['terminal'], record['pty']
    return (record['role'] == 'coordinator'
            and valid_coordinator_route(route) and _valid_coordinator_placement(record['placement'])
            and (schema == LEGACY_COORDINATOR_RECORD_SCHEMA
                 or card is None
                 or route['agent'] != 'codex')
            and valid_coordinator_binding(term)
            and isinstance(pty, dict) and set(pty) == {'tty', 'dev', 'ino', 'session'}
            and all(type(pty[k]) is int for k in ('tty', 'dev', 'ino'))
            and pty['tty'] > 0 and pty['dev'] >= 0 and pty['ino'] > 0 and _identity(pty['session'])
            and _identity(record['parent']) and _identity(record['process'])
            and _valid_coordinator_executable(record['executable'])
            and isinstance(record['boot_id'], str) and 0 < len(record['boot_id']) <= 128
            and isinstance(record['nonce'], str) and re.fullmatch(r'[0-9a-f]{32}', record['nonce']) is not None)


def _resolve_coordinator_executable(agent, executable, *, owner_uid):
    """Resolve the selected installed executable path without altering invocation or pinning script bytes."""
    import om_agents

    norm = om_agents.normalize(agent)
    if (not om_agents.is_agent(norm) or not isinstance(executable, str)
            or not os.path.isabs(executable) or '\0' in executable):
        raise Refused('provider_unknown')
    resolved = pathlib.Path(executable).resolve(strict=True)
    resolved_str = str(resolved)
    if not _valid_coordinator_executable(resolved_str):
        raise Refused('provider_unknown')
    info = os.stat(resolved, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, owner_uid):
        raise Refused('provider_unknown')
    if norm == 'codex':
        codex_runtime_paths(resolved_str)
    return resolved_str


def _owner_proc_dir(root, pid, owner_uid):
    info = os.stat(root / str(pid), follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != owner_uid:
        raise Refused('process_unknown')


def _validated_live_stat(root, pid, owner_uid):
    """Locally validate `/proc/<pid>/stat` range and coherence without altering shared `process_stat`."""
    from om_admin_fam_pod import _proc_text

    if type(pid) is not int or not 1 < pid <= _PID_T_MAX:
        raise Refused('process_unknown')
    _owner_proc_dir(root, pid, owner_uid)
    stat_path = root / str(pid) / 'stat'
    stat_info = os.stat(stat_path, follow_symlinks=False)
    if not stat.S_ISREG(stat_info.st_mode) or stat_info.st_uid not in (0, owner_uid):
        raise Refused('process_unknown')
    parsed = _parse_proc_stat(_proc_text(stat_path), pid)
    if parsed is None or parsed['state'] in _TERMINAL_PROC_STATES:
        raise Refused('process_unknown')
    return parsed


def _stable_stat_identity(parsed):
    """Stable kernel identity fields from `/proc/<pid>/stat` (excludes routine scheduler state)."""
    return (
        parsed['pid'],
        parsed['parent'],
        parsed['pgrp'],
        parsed['session'],
        parsed['tty_nr'],
        parsed['tpgid'],
        parsed['start_ticks'],
    )


def _coordinator_proc_snapshot(root, pid, owner_uid, *, input_only=False):
    """Run shared `_proc_snapshot` while strictly validating the exact raw stat text it consumes."""
    import om_admin_fam_pod as fam_pod

    if type(pid) is not int or not 1 < pid <= _PID_T_MAX:
        raise Refused('process_unknown')
    _owner_proc_dir(root, pid, owner_uid)
    stat_path = root / str(pid) / 'stat'
    captured = []

    def validated_read(fn, *args, **kwargs):
        if fn is fam_pod._proc_text:
            if len(args) != 1 or kwargs or pathlib.Path(args[0]) != stat_path:
                raise Refused('process_unknown')
            stat_info = os.stat(stat_path, follow_symlinks=False)
            if not stat.S_ISREG(stat_info.st_mode) or stat_info.st_uid not in (0, owner_uid):
                raise Refused('process_unknown')
            raw = fn(*args, **kwargs)
            parsed = _parse_proc_stat(raw, pid)
            if parsed is None or parsed['state'] in _TERMINAL_PROC_STATES:
                raise Refused('process_unknown')
            captured.append(parsed)
            return raw
        return fn(*args, **kwargs)

    snap = fam_pod._proc_snapshot(pid, proc=root, read=validated_read, include_pty_inode=True, input_only=input_only)
    if len(captured) != 1:
        raise Refused('process_unknown')
    return snap, captured[0]


def _coordinator_kernel_state(pid, *, proc=PROC, owner_uid=None, expected_parent=None, expected_pty=None,
                              input_only=False):
    """Verify process, launch-parent bracket, session-leader bracket, and foreground PTY ownership via shared helpers."""
    import om_core as c
    from om_admin_fam_pod import launcher_bracket
    from om_roles_thin import RecordError

    if type(pid) is not int or not 1 < pid <= _PID_T_MAX:
        raise Refused('process_unknown')
    root, expected_uid = pathlib.Path(proc), (c.uidgid()[0] if owner_uid is None else owner_uid)
    try:
        snap, pid_parsed = _coordinator_proc_snapshot(root, pid, expected_uid, input_only=input_only)
        proc_row = snap['process']
        proc_id = {'pid': proc_row['pid'], 'start_ticks': proc_row['start_ticks']}
        if (proc_row['uid'] != expected_uid or not 1 < proc_row['parent'] <= _PID_T_MAX
                or not 1 < snap['session'] <= _PID_T_MAX or not 1 < snap['group'] <= _PID_T_MAX
                or snap['foreground'] != snap['group'] or not _identity(proc_id)
                or pid_parsed['parent'] != proc_row['parent'] or pid_parsed['start_ticks'] != proc_row['start_ticks']
                or pid_parsed['pgrp'] != snap['group'] or pid_parsed['session'] != snap['session']
                or (pid_parsed['tty_nr'] & 0xffffffff) != snap['tty']
                or pid_parsed['tpgid'] != snap['foreground']):
            raise Refused('process_unknown')
        bracket = launcher_bracket(proc_id, proc=root)
        if bracket is None or len(bracket) != 2 or bracket[0] != proc_row:
            raise Refused('process_unknown')
        parent_row = bracket[1]
        launch_parent = {'pid': parent_row['pid'], 'start_ticks': parent_row['start_ticks']}
        if (parent_row['uid'] != expected_uid or not _identity(launch_parent)
                or (expected_parent is not None and launch_parent != expected_parent)):
            raise Refused('process_unknown')
        parent_parsed = _validated_live_stat(root, parent_row['pid'], expected_uid)
        if parent_parsed['parent'] != parent_row['parent'] or parent_parsed['start_ticks'] != parent_row['start_ticks']:
            raise Refused('process_unknown')
        sid = snap['session']
        if sid == pid:
            sid_snap, sid_parsed, session_leader = None, None, proc_id
        else:
            sid_snap, sid_parsed = _coordinator_proc_snapshot(root, sid, expected_uid)
            if (sid_snap['process']['uid'] != expected_uid or sid_snap['session'] != sid
                    or sid_snap['foreground'] != snap['group']
                    or sid_parsed['parent'] != sid_snap['process']['parent']
                    or sid_parsed['start_ticks'] != sid_snap['process']['start_ticks']
                    or sid_parsed['session'] != sid
                    or (sid_parsed['tty_nr'] & 0xffffffff) != sid_snap['tty']
                    or sid_parsed['tpgid'] != snap['group']
                    or (sid_snap['tty'], sid_snap['tty_dev'], sid_snap['tty_ino'])
                    != (snap['tty'], snap['tty_dev'], snap['tty_ino'])):
                raise Refused('process_unknown')
            session_leader = {'pid': sid_snap['process']['pid'], 'start_ticks': sid_snap['process']['start_ticks']}
            if not _identity(session_leader):
                raise Refused('process_unknown')
        pty_info = {'tty': snap['tty'], 'dev': snap['tty_dev'], 'ino': snap['tty_ino'], 'session': session_leader}
        if expected_pty is not None and pty_info != expected_pty:
            raise Refused('process_unknown')
        final_snap, final_pid_parsed = _coordinator_proc_snapshot(root, pid, expected_uid, input_only=input_only)
        if (final_snap != snap
                or _stable_stat_identity(final_pid_parsed) != _stable_stat_identity(pid_parsed)
                or _stable_stat_identity(_validated_live_stat(root, parent_row['pid'], expected_uid))
                != _stable_stat_identity(parent_parsed)
                or launcher_bracket(proc_id, proc=root) != bracket):
            raise Refused('process_unknown')
        if sid_snap is not None:
            final_sid_snap, final_sid_parsed = _coordinator_proc_snapshot(root, sid, expected_uid)
            if (final_sid_snap != sid_snap
                    or _stable_stat_identity(final_sid_parsed) != _stable_stat_identity(sid_parsed)):
                raise Refused('process_unknown')
        return snap, launch_parent, pty_info
    except Refused:
        raise
    except (FileNotFoundError, OSError, ValueError, KeyError, TypeError, RecordError):
        raise Refused('process_unknown') from None


_VALID_PROC_STATES = frozenset({'R', 'S', 'D', 'T', 't', 'I', 'W', 'K', 'P', 'Z', 'X', 'x'})
_TERMINAL_PROC_STATES = frozenset({'Z', 'X', 'x'})
_PROC_INT_RE = re.compile(r'(?:0|-?[1-9][0-9]{0,23})\Z')
_PROC_STAT_MIN_FIELDS = 50
_PROC_STAT_MAX_FIELDS = 64
_PROC_STAT_UINT_FIELDS = frozenset({
    1, 2, 3, 6, 7, 8, 9, 10, 11, 12, 17, 19, 20,
    *range(22, 35), 36, 37, 38, 39, 40, *range(42, 49),
})


def _parse_proc_stat(raw, expected_pid):
    """Strictly validate a complete, coherent `/proc/<pid>/stat` record before interpreting state or start_ticks."""
    if (type(expected_pid) is not int or not 1 <= expected_pid <= _PID_T_MAX
            or not isinstance(raw, str) or not raw or '\0' in raw or not raw.endswith('\n')):
        return None
    head, sep, tail = raw[:-1].rpartition(')')
    if not sep or not tail.startswith(' ') or '\n' in tail or '\r' in tail or '\t' in tail:
        return None
    pid_part, open_sep, comm = head.partition('(')
    if open_sep != '(' or pid_part != f'{expected_pid} ' or not 0 < len(comm) <= 128:
        return None
    fields = tail[1:].split(' ')
    if not _PROC_STAT_MIN_FIELDS <= len(fields) <= _PROC_STAT_MAX_FIELDS:
        return None
    state = fields[0]
    if state not in _VALID_PROC_STATES:
        return None
    for idx in range(1, len(fields)):
        pattern = _PROC_UINT_RE if idx in _PROC_STAT_UINT_FIELDS else _PROC_INT_RE
        if not pattern.fullmatch(fields[idx]):
            return None
    parent = int(fields[1])
    pgrp = int(fields[2])
    session = int(fields[3])
    tty_nr = int(fields[4])
    tpgid = int(fields[5])
    num_threads = int(fields[17])
    start_ticks_int = int(fields[19])
    if (parent > _PID_T_MAX or parent == expected_pid
            or pgrp > _PID_T_MAX or session > _PID_T_MAX
            or not _INT32_MIN <= tty_nr <= _INT32_MAX
            or tpgid < -1 or tpgid > _PID_T_MAX
            or (state not in _TERMINAL_PROC_STATES and num_threads < 1)
            or start_ticks_int > _UINT64_MAX):
        return None
    return {
        'pid': expected_pid,
        'state': state,
        'parent': parent,
        'pgrp': pgrp,
        'session': session,
        'tty_nr': tty_nr,
        'tpgid': tpgid,
        'start_ticks': str(start_ticks_int),
        'start_ticks_int': start_ticks_int,
    }


def _process_positively_dead(process, *, proc=PROC, owner_uid=None, witness_pid=None):
    """Return True ONLY on positively proved PID exit or valid distinct owner incarnation; never on malformed/hidden."""
    import om_core as c
    from om_admin_fam_pod import _proc_text

    if not _identity(process):
        return False
    expected_uid = c.uidgid()[0] if owner_uid is None else owner_uid
    root, pdir = pathlib.Path(proc), pathlib.Path(proc) / str(process['pid'])
    self_pid = os.getpid() if witness_pid is None else witness_pid

    def proc_visible_and_absent():
        if type(self_pid) is not int or not 1 < self_pid <= _PID_T_MAX or self_pid == process['pid']:
            return False
        try:
            if not stat.S_ISDIR(os.stat(root, follow_symlinks=False).st_mode):
                return False
            try:
                os.stat(pdir, follow_symlinks=False)
                return False
            except FileNotFoundError:
                pass
            sdir = root / str(self_pid)
            sinfo = os.stat(sdir, follow_symlinks=False)
            if not stat.S_ISDIR(sinfo.st_mode) or sinfo.st_uid != expected_uid:
                return False
            sstat_info = os.stat(sdir / 'stat', follow_symlinks=False)
            if not stat.S_ISREG(sstat_info.st_mode):
                return False
            sparsed = _parse_proc_stat(_proc_text(sdir / 'stat'), self_pid)
            if sparsed is None or sparsed['state'] in _TERMINAL_PROC_STATES:
                return False
            if root == pathlib.Path('/proc'):
                try:
                    os.kill(process['pid'], 0)
                    return False
                except ProcessLookupError:
                    pass
                except OSError:
                    return False
            return True
        except (OSError, ValueError):
            return False

    try:
        try:
            pinfo = os.stat(pdir, follow_symlinks=False)
        except FileNotFoundError:
            return proc_visible_and_absent()
        if not stat.S_ISDIR(pinfo.st_mode) or pinfo.st_uid != expected_uid:
            return False
        try:
            stat_info = os.stat(pdir / 'stat', follow_symlinks=False)
            if not stat.S_ISREG(stat_info.st_mode) or stat_info.st_uid not in (0, expected_uid):
                return False
            raw = _proc_text(pdir / 'stat')
        except FileNotFoundError:
            return proc_visible_and_absent()
        except ValueError:
            return False
        parsed = _parse_proc_stat(raw, process['pid'])
        if parsed is None:
            return False
        try:
            pinfo_after = os.stat(pdir, follow_symlinks=False)
        except FileNotFoundError:
            return proc_visible_and_absent()
        if (not stat.S_ISDIR(pinfo_after.st_mode) or pinfo_after.st_uid != expected_uid
                or (pinfo_after.st_dev, pinfo_after.st_ino) != (pinfo.st_dev, pinfo.st_ino)):
            return False
        if parsed['state'] in _TERMINAL_PROC_STATES:
            return True
        return parsed['start_ticks_int'] != int(process['start_ticks'])
    except OSError:
        return False


def _unlink_matching_status_entry(directory, name, expected_payload):
    """Compare-and-own unlink of `name` inside an already-locked status directory descriptor."""
    from om_admin_store import canonical
    from om_roles_thin import read_status_entry

    if not isinstance(expected_payload, bytes) or not expected_payload:
        return False
    try:
        existing = read_status_entry(directory, name)
        if not isinstance(existing, dict) or canonical(existing) != expected_payload:
            return False
        os.unlink(name, dir_fd=directory)
    except (FileNotFoundError, OSError, ValueError):
        return False
    with contextlib.suppress(OSError):
        os.fsync(directory)
    return True


def _unlink_published_status_entry(directory, name, expected_payload, *, expected_inode):
    """Compare-and-own in-lock rollback by exact staged inode + payload (handles nlink==2 after temp unlink failure)."""
    import om_core as c

    if not isinstance(expected_payload, bytes) or not expected_payload or expected_inode is None:
        return False
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != c.uidgid()[0] or info.st_mode & 0o077
                    or info.st_nlink not in (1, 2) or info.st_size > 2048
                    or (info.st_dev, info.st_ino) != expected_inode
                    or stream.read(2049) != expected_payload):
                return False
        os.unlink(name, dir_fd=directory)
    except (FileNotFoundError, OSError, ValueError):
        return False
    with contextlib.suppress(OSError):
        os.fsync(directory)
    return True


def _remove_coordinator_launch(path, *, expected_payload):
    """Compare-and-own cleanup of this exact published Coordinator receipt under directory lock."""
    from om_roles_thin import status_directory

    if not isinstance(expected_payload, bytes) or not expected_payload:
        return False
    try:
        directory = status_directory(path.parent)
    except (OSError, ValueError):
        return False
    try:
        try:
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        return _unlink_matching_status_entry(directory, path.name, expected_payload)
    finally:
        os.close(directory)


def _publish_guarded_status_record(path, record, *, conflict_code, invalid_code=None,
                                   validate, on_existing, revalidate=None, rollback_on_error=False):
    """Shared guarded no-clobber status publisher under directory lock with optional in-lock rollback."""
    from om_admin_store import canonical
    from om_redact import credential_literals
    from om_roles_thin import read_status_entry, write_status_file

    payload = canonical(record) if validate(record) else None
    if payload is None or len(payload) > 2048 or credential_literals(payload.decode()):
        if invalid_code is not None:
            raise Refused(invalid_code)
        return None
    state = {'mode': 'created', 'published': False, 'inode': None}
    keep_staging = bool(rollback_on_error)

    def publish(directory, temp):
        try:
            existing = read_status_entry(directory, path.name)
        except FileNotFoundError:
            if revalidate is not None:
                revalidate()
            tinfo = os.stat(temp, dir_fd=directory, follow_symlinks=False)
            state['inode'] = (tinfo.st_dev, tinfo.st_ino)
            try:
                os.link(temp, path.name, src_dir_fd=directory, dst_dir_fd=directory)
            except FileExistsError:
                raise Refused(conflict_code) from None
            state['published'] = True
            if not keep_staging:
                os.unlink(temp, dir_fd=directory)
            return
        except (OSError, ValueError):
            raise Refused(conflict_code) from None
        action = on_existing(existing)
        if action not in ('keep', 'replace'):
            raise Refused(conflict_code)
        if revalidate is not None:
            revalidate()
        if action == 'keep':
            os.unlink(temp, dir_fd=directory)
            state['mode'] = 'kept'
            return
        tinfo = os.stat(temp, dir_fd=directory, follow_symlinks=False)
        state['inode'] = (tinfo.st_dev, tinfo.st_ino)
        if keep_staging:
            stage_link = '.' + path.stem + '.replace.' + secrets.token_hex(8)
            os.link(temp, stage_link, src_dir_fd=directory, dst_dir_fd=directory)
            try:
                os.replace(stage_link, path.name, src_dir_fd=directory, dst_dir_fd=directory)
            except BaseException:
                with contextlib.suppress(FileNotFoundError, OSError):
                    os.unlink(stage_link, dir_fd=directory)
                raise
        else:
            os.replace(temp, path.name, src_dir_fd=directory, dst_dir_fd=directory)
        state.update(published=True, mode='replaced')

    rollback = (lambda directory: state['published'] and _unlink_published_status_entry(
        directory, path.name, payload, expected_inode=state['inode'],
    ))
    write_status_file(
        path, payload, publish=publish,
        rollback=rollback if rollback_on_error else None,
        keep_staging_until_synced=keep_staging,
    )
    return state['mode'], payload


def write_coordinator_launch(path, binding, process, parent, route, placement, pty, executable, *,
                             exception_card=None, route_switch=None, reserved_tier=None, step_tier=None,
                             provider_session=None, objective=None, run=None, lead_run=None, revalidate=None, proc=None):
    """Atomically publish a Coordinator receipt under directory lock with in-lock fsync rollback."""
    import om_core as c
    from om_roles_thin import coordinator_route_tier

    record = {
        'schema': COORDINATOR_RECORD_SCHEMA, 'role': 'coordinator',
        'route': dict(route) if isinstance(route, dict) else route,
        'placement': list(placement) if isinstance(placement, list) else placement,
        'terminal': dict(binding) if isinstance(binding, dict) else binding,
        'pty': dict(pty) if isinstance(pty, dict) else pty,
        'parent': dict(parent) if isinstance(parent, dict) else parent,
        'process': dict(process) if isinstance(process, dict) else process,
        'executable': executable,
        'boot_id': boot_id(), 'nonce': secrets.token_hex(16),
        'exception_card': exception_card,
    }
    # step_tier: a restart in place keeps the tier of a step that has left the chain since (#1288).
    if tier := (step_tier or coordinator_route_tier(route)):
        record['tier'] = tier
    if route_switch is not None:
        record['route_switch'] = dict(route_switch) if isinstance(route_switch, dict) else route_switch
    if reserved_tier is not None:
        record['reserved_tier'] = reserved_tier
    if provider_session is not None:
        record['provider_session'] = provider_session
    if objective is not None:
        record['objective'] = objective
    if run is not None:
        record['run'] = run
    if lead_run is not None:
        record['lead_run'] = lead_run
    root, owner_uid = (PROC if proc is None else pathlib.Path(proc)), c.uidgid()[0]

    def on_existing(existing):
        if not _valid_coordinator_record(existing):
            return 'conflict'
        if existing['boot_id'] != record['boot_id']:
            return 'replace'
        if (revalidate is not None and existing['terminal']['handle'] == record['terminal']['handle']
                and (existing['terminal']['incarnationId'] != record['terminal']['incarnationId']
                     or existing['terminal']['ptyId'] != record['terminal']['ptyId'])):
            return 'replace'
        return ('replace' if _process_positively_dead(
            existing['process'], proc=root, owner_uid=owner_uid, witness_pid=record['process']['pid'],
        ) else 'conflict')

    published = _publish_guarded_status_record(
        path, record, conflict_code='coordinator_record_conflict', validate=_valid_coordinator_record,
        on_existing=on_existing, revalidate=revalidate, rollback_on_error=True,
    )
    return (path, published[1]) if published is not None else None


def update_coordinator_launch_metadata(worktree, binding, *, provider_session=None, objective=None, run=None,
                                       expected_nonce=None, effect_check=None):
    """Add the session, objective or Run that a live launch receipt lacks, and return it; None when it cannot be added.

    A value it already has is never changed, and the receipt is replaced only while it is still the one read here.
    `effect_check` is asked right before the receipt is replaced, and its refusal goes to the caller."""
    from om_roles_thin import read_status_file

    added = {key: value for key, value in (('provider_session', provider_session), ('objective', objective), ('run', run))
             if value is not None}
    try:
        path = coordinator_status_path(worktree, binding['handle'])
        existing = read_status_file(path)
        if (not _valid_coordinator_record(existing) or existing['schema'] != COORDINATOR_RECORD_SCHEMA
                or existing['terminal'] != binding or existing['boot_id'] != boot_id()
                or expected_nonce not in (None, existing['nonce'])
                or any(existing.get(key, value) != value for key, value in added.items())):
            return None
        updated = dict(existing, **added)
        if updated == existing:
            return existing
        published = _publish_guarded_status_record(
            path, updated, conflict_code='coordinator_record_conflict', validate=_valid_coordinator_record,
            on_existing=lambda current: 'replace' if current == existing else 'conflict', revalidate=effect_check,
            rollback_on_error=True)
    except (OSError, ValueError, KeyError, TypeError, Refused):
        return None
    return updated if published is not None else None


def _valid_coordinator_handoff(record):
    from om_owner_requests import IDENT
    from om_roles_thin import coordinator_route_tiers

    if (not isinstance(record, dict)
            or not _COORDINATOR_HANDOFF_KEYS.issubset(record.keys())
            or not (set(record.keys()) - _COORDINATOR_HANDOFF_KEYS).issubset(
                {'route_switch', 'reserved_tier', 'step_tier', 'resume_session', 'objective', 'run', 'lead_run'})):
        return False
    if record['schema'] != COORDINATOR_HANDOFF_SCHEMA:
        return False
    if 'route_switch' in record and not _valid_coordinator_route_switch(record['route_switch']):
        return False
    if 'reserved_tier' in record:
        if record['reserved_tier'] not in ('standard', 'complex'):
            return False
        if 'route_switch' in record and record['reserved_tier'] != record['route_switch']['reserved_tier']:
            return False
    if 'step_tier' in record and record['step_tier'] not in coordinator_route_tiers(record['route'], recorded=True):
        return False
    if 'resume_session' in record and (
            not isinstance(record['resume_session'], str)
            or UUID.fullmatch(record['resume_session']) is None):
        return False
    if 'objective' in record and not _valid_coordinator_objective(record['objective']):
        return False
    if any(key in record and not _valid_coordinator_run(record[key]) for key in ('run', 'lead_run')):
        return False
    card = record['exception_card']
    if card is not None and (not isinstance(card, str) or not IDENT.fullmatch(card)):
        return False
    route, term, title, expires = record['route'], record['terminal'], record['title'], record['expires_at']
    return (valid_coordinator_route(route)
            and (card is None or route['agent'] != 'codex')
            and isinstance(record['ticket'], str) and _HANDOFF_TICKET_RE.fullmatch(record['ticket']) is not None
            and isinstance(record['boot_id'], str) and 0 < len(record['boot_id']) <= 128
            and isinstance(expires, (int, float)) and type(expires) is not bool
            and math.isfinite(expires) and expires > 0
            and isinstance(record['worktree'], str) and os.path.isabs(record['worktree'])
            and _valid_coordinator_executable(record['executable'])
            and isinstance(title, str) and 0 < len(title) <= 200 and title == title.strip() and title.isprintable()
            and isinstance(term, dict) and set(term) == _COORDINATOR_BINDING_KEYS
            and all(isinstance(v, str) and bool(v) for v in term.values())
            and HANDLE.fullmatch(term['handle']) is not None
            and term['worktreePath'] == record['worktree'])


def _write_coordinator_handoff(path, binding, route, executable, title, *,
                               ticket, worktree, exception_card=None, route_switch=None,
                               reserved_tier=None, step_tier=None, resume_session=None, objective=None, run=None,
                               lead_run=None, ttl=COORDINATOR_HANDOFF_TTL, effect_check=None):
    """Atomically publish a private single-use Coordinator launch handoff bound to one newly created pane.

    `effect_check` is asked right before it is published."""
    now = boottime()
    record = {
        'schema': COORDINATOR_HANDOFF_SCHEMA,
        'ticket': ticket,
        'boot_id': boot_id(),
        'expires_at': now + float(ttl),
        'worktree': str(worktree),
        'route': dict(route) if isinstance(route, dict) else route,
        'executable': executable,
        'exception_card': exception_card,
        'title': title,
        'terminal': dict(binding) if isinstance(binding, dict) else binding,
    }
    if route_switch is not None:
        record['route_switch'] = dict(route_switch) if isinstance(route_switch, dict) else route_switch
    if reserved_tier is not None:
        record['reserved_tier'] = reserved_tier
    if step_tier is not None:
        record['step_tier'] = step_tier
    if resume_session is not None:
        record['resume_session'] = resume_session
    if objective is not None:
        record['objective'] = objective
    if run is not None:
        record['run'] = run
    if lead_run is not None:
        record['lead_run'] = lead_run

    def on_existing(existing):
        if not _valid_coordinator_handoff(existing):
            return 'conflict'
        if existing['boot_id'] != record['boot_id'] or now > existing['expires_at']:
            return 'replace'
        if (existing['terminal']['handle'] == record['terminal']['handle']
                and (existing['terminal']['incarnationId'] != record['terminal']['incarnationId']
                     or existing['terminal']['ptyId'] != record['terminal']['ptyId'])):
            return 'replace'
        return 'conflict'

    published = _publish_guarded_status_record(
        path, record, conflict_code='coordinator_launch_unproved', invalid_code='coordinator_launch_unproved',
        validate=_valid_coordinator_handoff, on_existing=on_existing, revalidate=effect_check, rollback_on_error=True,
    )
    return (path, published[1]) if published is not None else None


def _consume_coordinator_handoff(worktree, handle, ticket, *, binding, route, executable, exception_card):
    """Verify and atomically consume (unlink) the single-use launch handoff for this exact new pane."""
    from om_roles_thin import read_status_entry, status_directory

    if (not isinstance(ticket, str) or not _HANDOFF_TICKET_RE.fullmatch(ticket)
            or not isinstance(handle, str) or not HANDLE.fullmatch(handle)
            or not isinstance(binding, dict) or binding.get('handle') != handle):
        return None
    try:
        path = coordinator_handoff_path(worktree, handle)
        directory = status_directory(path.parent)
    except (OSError, ValueError, Refused):
        return None
    try:
        try:
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return None
        try:
            existing = read_status_entry(directory, path.name)
        except (FileNotFoundError, OSError, ValueError):
            return None
        if not _valid_coordinator_handoff(existing):
            return None
        if (not secrets.compare_digest(existing['ticket'], ticket)
                or existing['boot_id'] != boot_id()
                or boottime() > existing['expires_at']
                or existing['worktree'] != str(worktree)
                or existing['route'] != route
                or existing['executable'] != executable
                or existing['exception_card'] != exception_card
                or existing['terminal'] != binding):
            return None
        os.unlink(path.name, dir_fd=directory)
        with contextlib.suppress(OSError):
            os.fsync(directory)
        return existing
    except (OSError, ValueError, KeyError, TypeError):
        return None
    finally:
        os.close(directory)


def record_coordinator_launch(worktree, route, *, executable=None, native=None,
                              exception_card=None, route_switch=None, reserved_tier=None, step_tier=None,
                              provider_session=None, objective=None, run=None, lead_run=None, expected_binding=None,
                              timeout=COORDINATOR_RECEIPT_TIMEOUT):
    """Validate Coordinator terminal, PTY/parent/session bracket, selected executable, and publish guarded receipt.

    Receipts live in the owner-private status directory within the owner-account trust boundary, binding exact
    native terminal/worktree generations and narrow foreground PTY/kernel proof with no extra native ptyId-to-kernel
    mapping.
    """
    import om_core as c
    from om_orca_names import ORCA_SNAPSHOT_LIMIT
    from om_roles_thin import agent_executable

    handle = os.environ.get('ORCA_TERMINAL_HANDLE')
    if not valid_coordinator_route(route) or not isinstance(handle, str) or not HANDLE.fullmatch(handle):
        return None
    if expected_binding is not None and (not isinstance(expected_binding, dict) or expected_binding.get('handle') != handle):
        return None
    try:
        project, _ = direct_worktree(worktree)
        if not _is_registered_repo(project):
            return None
        owner_uid = c.uidgid()[0]
        own_snap, own_parent, own_pty = _coordinator_kernel_state(os.getpid(), proc=PROC, owner_uid=owner_uid)
        own_process = {'pid': own_snap['process']['pid'], 'start_ticks': own_snap['process']['start_ticks']}
        if own_snap['cwd'] != str(worktree):
            return None
        exe_path = executable if executable is not None else agent_executable(route['agent'])
        resolved_exe = _resolve_coordinator_executable(route['agent'], exe_path, owner_uid=owner_uid)
        deadline = time.monotonic() + float(timeout)

        def bounded_orca(*argv):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Refused('coordinator_receipt_timeout')
            return _local_call(native, *argv, timeout=min(COORDINATOR_RECEIPT_CALL_TIMEOUT, remaining))

        def snapshot():
            shown = bounded_orca('terminal', 'show', '--terminal', handle)
            binding = coordinator_terminal_binding(shown.get('terminal') if isinstance(shown, dict) else None)
            if (binding['handle'] != handle or binding['worktreePath'] != str(worktree)
                    or (expected_binding is not None and binding != expected_binding)):
                raise Refused('terminal_unknown')
            inventory = bounded_orca('worktree', 'ps', '--limit', str(ORCA_SNAPSHOT_LIMIT))
            tree, placement = coordinator_workspace(binding, inventory)
            if tree is None or placement is None or tree.get('unverifiableTerminalCount') not in (None, 0):
                raise Refused('terminal_unknown')
            cur_snap, _, _ = _coordinator_kernel_state(
                own_process['pid'], proc=PROC, owner_uid=owner_uid, expected_parent=own_parent, expected_pty=own_pty,
            )
            if (cur_snap != own_snap or cur_snap['cwd'] != binding['worktreePath']
                    or not analyst_pane_matches(PROC / str(own_process['pid']), binding, unique=True)
                    or _resolve_coordinator_executable(route['agent'], exe_path, owner_uid=owner_uid) != resolved_exe):
                raise Refused('terminal_unknown')
            return binding, placement

        binding, placement = snapshot()

        def revalidate_at_write():
            if snapshot() != (binding, placement):
                raise Refused('coordinator_binding_changed')

        return write_coordinator_launch(
            coordinator_status_path(worktree, handle), binding, own_process, own_parent,
            route, placement, own_pty, resolved_exe, exception_card=exception_card,
            route_switch=route_switch, reserved_tier=reserved_tier, step_tier=step_tier,
            provider_session=provider_session, objective=objective, run=run, lead_run=lead_run,
            revalidate=revalidate_at_write,
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError, Refused, subprocess.TimeoutExpired):
        return None


def read_coordinator_launch(terminal, placement):
    """Verify a direct Coordinator launch receipt against Orca's live terminal record, placement, and boot."""
    import om_agents
    from om_roles_thin import read_status_file

    try:
        binding = coordinator_terminal_binding(terminal)
        direct_worktree(binding['worktreePath'])
        if not _valid_coordinator_placement(placement):
            return None
        record = read_status_file(coordinator_status_path(binding['worktreePath'], binding['handle']))
        if not _valid_coordinator_record(record):
            return None
        route = record['route']
        if (record['placement'] == placement and record['boot_id'] == boot_id()
                and record['terminal'] == binding
                and om_agents.normalize(terminal.get('agentIdentity')) == route['agent']):
            return record
    except (OSError, ValueError, KeyError, TypeError, Refused, RecursionError):
        pass
    return None


def _print_refusal(code, *, role='coordinator', agent=None, detail=None):
    """Print a stable refusal code and safe recovery hint without echoing input/env/provider output."""
    hint = REFUSAL_HINTS.get(code)
    if hint:
        print(f'{code}: {hint}', file=sys.stderr)
    elif agent:
        print(f'{code}: Could not launch {agent.capitalize()} in the {role} terminal.', file=sys.stderr)
    else:
        print(code, file=sys.stderr)
    if detail:
        print(detail, file=sys.stderr)


def _analyst_launch_error(exc, stage):
    parser_errors = (json.JSONDecodeError, UnicodeDecodeError)
    source = exc
    # Recover the parser diagnosis through the launch guards. Other exception
    # messages can include raw output from Pod, Orca or a provider.
    if isinstance(exc, Refused):
        context = exc.__context__
        while isinstance(context, (Refused, ValueError)):
            if isinstance(context, parser_errors):
                source = context
                break
            context = context.__context__
    if isinstance(source, parser_errors):
        message = str(source)[:240]
    elif isinstance(source, Refused):
        message = source.code
    else:
        message = type(source).__name__
    name = re.sub(r'[^A-Za-z0-9_]', '', type(source).__name__)[:80]
    error = {'class': name or 'Exception', 'message': message, 'stage': stage}
    if isinstance(exc, Refused):
        error['code'] = exc.code
    return error


def _write_analyst_failure(worktree, diagnostic, error):
    """Write a private diagnostic alongside the status records after a refused launch."""
    import om_core as c
    from om_admin_store import canonical
    from om_redact import credential_literals, scrub_json
    from om_roles_thin import CLAUDE_STATUS_DIR, status_directory, write_status_file

    try:
        if not CLAUDE_STATUS_DIR.is_absolute() or not CLAUDE_STATUS_DIR.is_relative_to(c.HOME):
            return
        os.close(status_directory(CLAUDE_STATUS_DIR, create=True))
        workspace = diagnostic.get('workspace')
        handle = diagnostic.get('terminal_handle')
        record = {
            'schema': 'ce-analyst-launch-failure/v1', 'role': 'analyst', 'workspace_kind': 'folder',
            'launch_state': 'failed', 'workspace_verified': workspace is not None, 'launch_error': error,
        }
        metadata = {
            'terminal_handle': handle, 'route': diagnostic['route'],
            'dispatcher_role': diagnostic['dispatcher_role'], 'analyst_scope': diagnostic['analyst_scope'],
        }
        if workspace is None:
            path = analyst_early_failure_status_path(handle)
        else:
            path = analyst_failure_status_path(worktree, handle, workspace_id=workspace['workspace_id'])
            metadata.update(
                workspace_id=workspace['workspace_id'], workspace_selector=workspace['workspace_selector'],
                studied_repo=workspace['project'], task_slug=workspace['task'], process=diagnostic['process'],
                terminal={key: value for key, value in diagnostic['terminal'].items()
                          if len(value) <= STATUS_FILE_MAX_BYTES},
            )
        # Admit metadata in priority order against the serialized byte budget. The
        # bounded diagnosis always fits and is never shortened to make room.
        payload = canonical(record)
        for name, value in metadata.items():
            if value is None:
                continue
            record[name] = scrub_json(value)
            try:
                candidate = canonical(record)
            except UnicodeError:
                del record[name]
                continue
            if len(candidate) > STATUS_FILE_MAX_BYTES or credential_literals(canonical(record[name]).decode()):
                del record[name]
                continue
            payload = candidate
        write_status_file(path, payload)
    except Exception:
        # A failed diagnostic write must leave the original refusal visible.
        return


def _keep_open_proved(reply, dispatch_id):
    """Return True only when Orca's real `worker-keep-open --full` payload proves durable retention."""
    if not isinstance(reply, dict):
        return False
    return (reply.get('dispatchId') == dispatch_id
            and reply.get('state') == 'retained'
            and reply.get('reason') == 'user_requested')


def _worker_show_retention_proved(show_reply, dispatch_id, *, task_id=None, run_id=None):
    """Return True only when Orca's real `worker-show --full` proves an ACTIVE, dispatch-owned, retained Designer."""
    if not isinstance(show_reply, dict):
        return False
    if show_reply.get('handedOnTo'):
        return False
    disp = show_reply.get('dispatch')
    if not isinstance(disp, dict) or disp.get('id') != dispatch_id:
        return False
    if task_id is not None and disp.get('taskId') != task_id:
        return False
    if run_id is not None and disp.get('runId') != run_id:
        return False
    if show_reply.get('dispatchId') is not None and show_reply.get('dispatchId') != dispatch_id:
        return False

    # Require explicit ACTIVE dispatch/worker evidence; a completed/settled native retained seat is NOT ready.
    dispatch_status = str(disp.get('status') or show_reply.get('dispatchStatus') or '').strip().lower()
    worker = show_reply.get('worker') if isinstance(show_reply.get('worker'), dict) else {}
    worker_state = str(worker.get('state') or show_reply.get('state') or '').strip().lower()
    if dispatch_status in SETTLED_DISPATCH_STATES or worker_state in SETTLED_DISPATCH_STATES:
        return False
    if dispatch_status and dispatch_status not in ACTIVE_DISPATCH_STATES:
        return False
    if worker_state and worker_state not in ACTIVE_DISPATCH_STATES:
        return False
    if not dispatch_status and not worker_state:
        return False

    proj = show_reply.get('projection') if isinstance(show_reply.get('projection'), dict) else {}
    proj_res = proj.get('resource') if isinstance(proj.get('resource'), dict) else {}
    proj_term_state = str(proj_res.get('terminalState') or '').strip().lower()
    if proj_term_state in ('reclaimable', 'released', 'releasing', 'release_pending', 'release_unknown'):
        return False

    tr = show_reply.get('terminalResource')
    if not isinstance(tr, dict):
        return False
    if (tr.get('releaseCompletedAt') or tr.get('releasedAt')
            or tr.get('transferredTo') or tr.get('transferredAt')):
        return False
    handle = tr.get('terminalHandle')
    return (tr.get('ownershipState') == 'owned'
            and tr.get('ownerDispatchId') == dispatch_id
            and tr.get('releaseState') == 'retained'
            and tr.get('retainedReason') == 'user_requested'
            and isinstance(handle, str) and HANDLE.fullmatch(handle) is not None)


def _worker_terminal_handle(show_reply):
    """Extract the verified terminalHandle from Orca's `worker-show --full` terminalResource."""
    if not isinstance(show_reply, dict):
        return None
    tr = show_reply.get('terminalResource')
    if isinstance(tr, dict):
        handle = tr.get('terminalHandle')
        if isinstance(handle, str) and HANDLE.fullmatch(handle):
            return handle
    return None


def _verified_analyst_seat(worktree, native, *, pod_runner=_run_pod, objective=None, pod_state_home=None,
                           repo=None, task=None, evidence_dir=None,
                           objective_refusal_code='designer_dispatch_failed'):
    """Verify the current terminal is a canonical live local folder Analyst seat with its Run and no-delivery objective."""
    _require_analyst_folder(worktree, repo=repo, task=task)
    handle = os.environ.get('ORCA_TERMINAL_HANDLE')
    if not isinstance(handle, str) or not HANDLE.fullmatch(handle):
        raise Refused('analyst_terminal_unknown')
    try:
        shown = _local_call(native, 'terminal', 'show', '--terminal', handle)
        term_raw = shown.get('terminal') if isinstance(shown, dict) else None
        if not isinstance(term_raw, dict):
            raise Refused('analyst_terminal_unknown')
        binding = analyst_terminal_binding(term_raw)
    except Refused:
        raise
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        raise Refused('analyst_terminal_unknown') from None
    if (binding['handle'] != handle or binding['worktreePath'] != str(worktree)
            or not analyst_pane_matches(PROC / str(os.getpid()), binding)):
        raise Refused('analyst_terminal_unknown')
    fp = analyst_folder_placement(native, binding, require_repo_task=False)
    parent_id = f"folder:{fp['analysts_project_id']}"
    record = read_analyst_launch(term_raw, fp['placement'], parent_id)
    if record is None:
        _try_auto_relink_analyst(native, fp['workspace_instance_id'])
        record = read_analyst_launch(term_raw, fp['placement'], parent_id)
    if record is None:
        raise Refused('analyst_launch_unverified')
    validated = _valid_folder_analyst_record(record, binding=binding, fp=fp)
    if validated is None:
        raise Refused('analyst_launch_unverified')
    rec_repo, rec_task = validated
    if (repo is not None or task is not None) and (repo, task) != (rec_repo, rec_task):
        raise Refused('analyst_workspace_invalid')
    if not _analyst_folder_display_matches(
        fp['workspace'].get('displayName'), rec_repo, rec_task, allow_legacy_composite=True,
    ):
        raise Refused('analyst_workspace_invalid')
    validate_optional_analyst_notes_dir(rec_repo, rec_task)
    if evidence_dir is not None and evidence_dir != record['evidence_dir']:
        raise Refused('plan_path_refused')
    fp = dict(fp, project=rec_repo, task=rec_task, topic=record['topic'])
    cfg = require_pod_folder_support(worktree, pod_runner=pod_runner)
    run_binding = current_analyst_run(native, handle, topic=record['topic'])
    if run_binding is None:
        raise Refused('analyst_run_unknown')
    if (record['run'], record['run_generation']) != run_binding:
        raise Refused('analyst_run_foreign')
    bound_objective = record['objective']
    if objective is not None and str(objective) != bound_objective:
        raise Refused(
            objective_refusal_code,
            detail=f'Explicit --objective {objective!r} does not match this Analyst\'s bound objective {bound_objective!r}.',
        )
    expected_repo_ns = f"folder-{fp['analysts_project_id']}"
    rows = _list_pod_objectives(worktree, pod_runner)
    matches = [
        row for row in rows
        if row.problem is None
        and row.objective == bound_objective
        and row.repository == expected_repo_ns
        and row.worktree == str(worktree)
        and row.run == run_binding[0]
        and row.branch is None
        and row.pr is None
        and row.target == 'none'
    ]
    if len(matches) != 1:
        if not any(row.objective == bound_objective for row in rows):
            _refuse_missing_analyst_objective(worktree, bound_objective, run_binding[0], fp, pod_runner)
        raise Refused('analyst_pod_open_failed')
    try:
        detail = pod_runner(['status', '--objective', bound_objective, '--json'], cwd=worktree)
    except (OSError, ValueError, Refused, subprocess.TimeoutExpired):
        raise Refused('analyst_pod_open_failed') from None
    _verify_open_analyst_objective(detail, worktree, bound_objective, run_binding[0], fp)
    _verify_persisted_folder_objective_binding(
        repository=expected_repo_ns,
        obj_id=bound_objective,
        worktree=str(worktree),
        run_id=run_binding[0],
        workspace_selector=fp['workspace_selector'],
        workspace_instance_id=fp['workspace_instance_id'],
        pod_state_home=pod_state_home,
        refusal_code='analyst_pod_open_failed',
    )
    return binding, run_binding, fp, record, matches[0], cfg


def _separate_live_panes(first, second):
    """Return True only when two terminal bindings are distinct live panes and incarnations."""
    return (first['handle'] != second['handle']
            and first['incarnationId'] != second['incarnationId']
            and (first['tabId'], first['leafId']) != (second['tabId'], second['leafId']))


def designer_workspace(designer_terminal, analyst_terminal, inventory, *, allow_same_worktree=True):
    """Deterministic native Designer placement proof for Agent Map and launch/bind callers.

    Returns ``(worktree_row, placement_vec, topology)`` or ``(None, None, None)``:
    - ``'same_folder'``: Designer runs in a distinct connected local pane/incarnation sharing
      the Analyst's exact non-root native folder workspace at Analysts ROOT;
      ``placement_vec == [ws_inst, analyst_wid, ws_inst]``.
    - ``'child_worktree'``: legacy Designer in a local child worktree natively parented under
      the Analyst worktree; ``placement_vec == [designer_inst, analyst_wid, analyst_inst]``.
    - ``'same_worktree'`` (only when ``allow_same_worktree=True``): legacy Designer in a distinct
      connected local pane/incarnation sharing the Analyst's exact registered worktree;
      ``placement_vec == [wt_inst, analyst_wid, wt_inst]``.
    """
    from om_orca_names import _rows

    try:
        designer = analyst_terminal_binding(designer_terminal)
        analyst = analyst_terminal_binding(analyst_terminal)
    except (Refused, AttributeError, TypeError):
        return None, None, None
    if not _separate_live_panes(designer, analyst):
        return None, None, None

    if designer['worktreeId'] != analyst['worktreeId']:
        if _is_under_analysts_root(analyst['worktreePath']) or _is_under_analysts_root(designer['worktreePath']):
            return None, None, None
        child, vec = analyst_workspace(designer, inventory, analyst['worktreePath'])
        if vec is not None and vec[1] == analyst['worktreeId']:
            return child, vec, 'child_worktree'
        return None, None, None

    if designer['worktreePath'] != analyst['worktreePath']:
        return None, None, None
    is_folder = _is_analysts_root_path(analyst['worktreePath'])
    if not is_folder and _is_under_analysts_root(analyst['worktreePath']):
        return None, None, None
    if not is_folder and not allow_same_worktree:
        return None, None, None
    try:
        trees = [row for row in _rows(inventory, 'worktrees') if isinstance(row, dict)
                 and row.get('hostId') == 'local' and row.get('isMainWorktree') is False]
    except ValueError:
        return None, None, None
    matches = [row for row in trees if row.get('worktreeId') == analyst['worktreeId']
               and row.get('path') == analyst['worktreePath']]
    if len(matches) != 1:
        return None, None, None
    inst = matches[0].get('worktreeInstanceId') or matches[0].get('instanceId')
    if not isinstance(inst, str) or not inst:
        return None, None, None
    if is_folder:
        if (not _valid_instance_id(inst)
                or not analyst['worktreeId'].endswith(f"::{analyst['worktreePath']}::workspace:{inst}")):
            return None, None, None
    topo = 'same_folder' if is_folder else 'same_worktree'
    return matches[0], [inst, analyst['worktreeId'], inst], topo


_DESIGNER_BINDING_KEYS = frozenset({'handle', 'incarnationId', 'worktreeId', 'worktreePath', 'tabId', 'leafId'})
_DESIGNER_FOLDER_EXTRA = frozenset({
    'workspace_kind', 'analysts_project_id', 'workspace_instance_id', 'studied_repo', 'task_slug',
})
_DESIGNER_COMMON_REQUIRED = frozenset({
    'schema', 'role', 'source', 'topology', 'parent', 'parent_worktree',
    'parent_terminal', 'placement', 'terminal', 'boot_id',
})
_DESIGNER_LAUNCHED_REQUIRED = _DESIGNER_COMMON_REQUIRED | frozenset({
    'parent_run', 'parent_run_generation', 'profile', 'assignment', 'task', 'dispatch',
})
_DESIGNER_LAUNCHED_ALLOWED = _DESIGNER_LAUNCHED_REQUIRED | frozenset({'route', 'reason'}) | _DESIGNER_FOLDER_EXTRA
_DESIGNER_LEGACY_REQUIRED = _DESIGNER_COMMON_REQUIRED | frozenset({
    'analyst_attestation', 'bound_by', 'bound_by_handle',
})
_DESIGNER_LEGACY_ALLOWED = (
    _DESIGNER_LEGACY_REQUIRED | frozenset({'parent_run', 'parent_run_generation'}) | _DESIGNER_FOLDER_EXTRA
)


def _valid_terminal_binding_dict(value):
    return (isinstance(value, dict) and set(value) == _DESIGNER_BINDING_KEYS
            and all(isinstance(v, str) and bool(v) for v in value.values())
            and HANDLE.fullmatch(value['handle']) is not None)


def _validate_designer_record(record):
    """Validate exact source-specific `ce-designer-launch/v1` schema on publish, idempotent compare, and read."""
    import om_core as c
    from om_pod_reads import ASSIGNMENT_ID
    from om_roles_thin import RUN, identity as role_identity

    if not isinstance(record, dict):
        return False
    source = record.get('source')
    if source == 'launched':
        required, allowed = _DESIGNER_LAUNCHED_REQUIRED, _DESIGNER_LAUNCHED_ALLOWED
    elif source == 'legacy_bind':
        required, allowed = _DESIGNER_LEGACY_REQUIRED, _DESIGNER_LEGACY_ALLOWED
    else:
        return False
    folder_record = 'workspace_kind' in record
    if folder_record:
        required = required | _DESIGNER_FOLDER_EXTRA | frozenset({'parent_run', 'parent_run_generation'})
    keys = set(record)
    if not required <= keys or not keys <= allowed:
        return False
    if not folder_record and (keys & _DESIGNER_FOLDER_EXTRA):
        return False
    if record.get('schema') != DESIGNER_RECORD_SCHEMA or record.get('role') != 'designer':
        return False
    if not isinstance(record.get('boot_id'), str) or not record['boot_id']:
        return False
    parent_term = record.get('parent_terminal')
    term = record.get('terminal')
    if not _valid_terminal_binding_dict(parent_term) or not _valid_terminal_binding_dict(term):
        return False
    if not _separate_live_panes(term, parent_term):
        return False
    if (record.get('parent') != 'analyst:' + parent_term['handle']
            or record.get('parent_worktree') != parent_term['worktreePath']):
        return False
    same_wt = (term['worktreeId'] == parent_term['worktreeId']
               and term['worktreePath'] == parent_term['worktreePath'])
    if not same_wt and term['worktreeId'] == parent_term['worktreeId']:
        return False
    if folder_record:
        if not same_wt or record.get('workspace_kind') != 'folder':
            return False
        proj_id = record.get('analysts_project_id')
        ws_inst = record.get('workspace_instance_id')
        if not _valid_project_id(proj_id) or not _valid_instance_id(ws_inst):
            return False
        expected_raw_id = _expected_folder_worktree_id(proj_id, term['worktreePath'], ws_inst)
        if term['worktreeId'] != expected_raw_id:
            return False
        try:
            role_identity('lead', record.get('studied_repo'))
            if c.name(record.get('task_slug')) != record.get('task_slug'):
                return False
        except (ValueError, KeyError, TypeError):
            return False
        expected_topology = 'same_folder'
    else:
        expected_topology = 'same_worktree' if same_wt else 'child_worktree'
    if record.get('topology') not in DESIGNER_TOPOLOGIES or record.get('topology') != expected_topology:
        return False
    placement = record.get('placement')
    if (not isinstance(placement, list) or len(placement) != 3
            or not all(isinstance(v, str) and v for v in placement)
            or placement[1] != parent_term['worktreeId']):
        return False
    if same_wt and placement[0] != placement[2]:
        return False
    if folder_record and placement[0] != record.get('workspace_instance_id'):
        return False
    has_run = 'parent_run' in record or 'parent_run_generation' in record
    if has_run:
        if (not isinstance(record.get('parent_run'), str) or not RUN.fullmatch(record['parent_run'])
                or type(record.get('parent_run_generation')) is not int or record['parent_run_generation'] <= 0):
            return False
    if source == 'launched':
        if expected_topology not in ('child_worktree', 'same_folder'):
            return False
        if (not _valid_profile_name(record.get('profile'))
                or not isinstance(record.get('assignment'), str) or not ASSIGNMENT_ID.fullmatch(record['assignment'])
                or not isinstance(record.get('task'), str) or not record['task'].strip()
                or not isinstance(record.get('dispatch'), str) or not record['dispatch'].strip()):
            return False
        if 'route' in record and (not isinstance(record['route'], str) or not record['route'].strip()):
            return False
        if 'reason' in record and ('route' not in record or not _valid_designer_reason(record['reason'])):
            return False
    else:
        allowed_attestations = ('canonical_record',) if folder_record else ('canonical_record', 'director_legacy')
        if (record.get('analyst_attestation') not in allowed_attestations
                or record.get('bound_by') != 'director'
                or not isinstance(record.get('bound_by_handle'), str)
                or not HANDLE.fullmatch(record['bound_by_handle'])):
            return False
    return True


def _designer_record_identity(record):
    """Identity fields that must match for idempotent re-bind vs contradictory conflict."""
    keys = ('schema', 'role', 'source', 'topology', 'parent', 'parent_worktree',
            'parent_terminal', 'placement', 'terminal', 'boot_id')
    ident = {key: record.get(key) for key in keys}
    if record.get('workspace_kind') == 'folder':
        for key in _DESIGNER_FOLDER_EXTRA:
            ident[key] = record.get(key)
    if 'analyst_attestation' in record:
        ident['analyst_attestation'] = record.get('analyst_attestation')
    if 'parent_run' in record or 'parent_run_generation' in record:
        ident['parent_run'] = record.get('parent_run')
        ident['parent_run_generation'] = record.get('parent_run_generation')
    if record.get('source') == 'launched':
        for key in ('profile', 'assignment', 'task', 'dispatch'):
            ident[key] = record.get(key)
        if 'route' in record:
            ident['route'] = record.get('route')
        if 'reason' in record:
            ident['reason'] = record.get('reason')
    return ident


def _publish_designer_record(path, record, *, revalidate=None):
    """Atomically publish a validated Designer launch record with no-clobber link; idempotent on exact valid match."""
    mode, _ = _publish_guarded_status_record(
        path, record,
        conflict_code='designer_record_conflict',
        invalid_code='designer_bind_invalid',
        validate=_validate_designer_record,
        on_existing=lambda existing: (
            'keep' if _validate_designer_record(existing)
            and _designer_record_identity(existing) == _designer_record_identity(record)
            else 'conflict'
        ),
        revalidate=revalidate,
        rollback_on_error=False,
    )
    return mode == 'kept'


def read_designer_launch(terminal, placement, parent_terminal):
    """Read and verify a Designer launch record (freshly launched or legacy-bound) without using tab titles."""
    from om_roles_thin import read_status_file

    try:
        binding = analyst_terminal_binding(terminal)
        parent_binding = analyst_terminal_binding(parent_terminal)
        if not _separate_live_panes(binding, parent_binding):
            return None
        path = designer_status_path(
            binding['worktreePath'], binding['handle'], workspace_id=binding['worktreeId'],
        )
        record = read_status_file(path)
        if not _validate_designer_record(record):
            return None
        if (record.get('parent_terminal') == parent_binding
                and record.get('placement') == placement
                and record.get('terminal') == binding
                and record.get('boot_id') == boot_id()):
            return record
    except (OSError, ValueError, KeyError, TypeError, Refused, RecursionError):
        pass
    return None


def _verify_protected_director_identity(binding):
    """Prove this exact caller matches root's current protected standing Director role record."""
    from om_owner_requests import SOCKET
    from om_telegram_relay import exchange

    pane = binding['tabId'] + ':' + binding['leafId']
    if os.environ.get('ORCA_PANE_KEY') != pane:
        raise Refused('director_authority_required')
    try:
        reply = exchange(
            SOCKET,
            {'v': 1, 'op': 'operation.capabilities', 'sender': {'handle': binding['handle'], 'pane': pane}},
            timeout=30,
        )
    except (OSError, ValueError):
        raise Refused('director_authority_required') from None
    if not isinstance(reply, dict) or reply.get('ok') is not True:
        raise Refused('director_authority_required')
    caps = reply.get('capabilities')
    if not isinstance(caps, list):
        raise Refused('director_authority_required')
    cap_ids = {item.get('id') for item in caps if isinstance(item, dict)}
    if not DIRECTOR_CAPABILITY_PROOF.issubset(cap_ids):
        raise Refused('director_authority_required')


def _verified_director_caller(native, *, verify_protected=None):
    """Verify the current terminal is the live standing Director bound to its own Run and protected identity."""
    from om_roles_thin import RUN, placement

    handle = os.environ.get('ORCA_TERMINAL_HANDLE')
    if not isinstance(handle, str) or not HANDLE.fullmatch(handle):
        raise Refused('director_authority_required')
    try:
        binding = analyst_terminal_binding(_local_call(native, 'terminal', 'show', '--terminal', handle)['terminal'])
    except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
        raise Refused('director_authority_required') from None
    expected_wt = placement('director')['worktree']
    if (binding['handle'] != handle or binding['worktreePath'] != expected_wt
            or not analyst_pane_matches(PROC / str(os.getpid()), binding)):
        raise Refused('director_authority_required')
    try:
        current = _local_call(native, 'orchestration', 'run-current', '--full')
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        raise Refused('director_authority_required') from None
    row = current.get('run') if isinstance(current, dict) else None
    if (not isinstance(row, dict) or row.get('coordinator_handle') != handle
            or not isinstance(row.get('id'), str) or not RUN.fullmatch(row['id'])
            or type(row.get('consumer_generation')) is not int or row['consumer_generation'] <= 0
            or row.get('legacy') not in (False, 0)):
        raise Refused('director_authority_required')
    (verify_protected or _verify_protected_director_identity)(binding)
    return binding, (row['id'], row['consumer_generation'])


def _read_target_analyst_run(native, analyst_handle):
    """Read another terminal's Run through bounded local `run-list`/`run-show` without borrowing `--from`.

    Returns ``(run_id, consumer_generation)`` when one non-legacy Run is bound to ``analyst_handle``,
    ``None`` ONLY when complete non-truncated pages positively prove absence, and raises ``Refused``
    on any foreign/synthetic/ambiguous/incomplete state.
    """
    import om_core as c
    from om_roles_thin import RUN

    cursor = None
    seen_cursors = set()
    seen_ids = set()
    matched_ids = []
    for _ in range(RUN_LIST_MAX_PAGES):
        argv = ['orchestration', 'run-list', '--limit', str(RUN_LIST_PAGE_LIMIT), '--full']
        if cursor is not None:
            argv += ['--cursor', cursor]
        try:
            page = _local_call(native, *argv)
        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
            raise Refused('analyst_run_unknown') from None
        if c.orca_run_page_problem(page, RUN_LIST_PAGE_LIMIT):
            raise Refused('analyst_run_unknown')
        for row in page['runs']:
            rid = row['id']
            if len(rid) > 80 or rid in seen_ids:
                raise Refused('analyst_run_unknown')
            seen_ids.add(rid)
            if row['coordinator_handle'] == analyst_handle:
                if row['legacy'] not in (False, 0):
                    raise Refused('analyst_run_foreign')
                matched_ids.append(rid)
        cursor = page['nextCursor']
        if cursor is None:
            break
        if cursor in seen_cursors:
            raise Refused('analyst_run_unknown')
        seen_cursors.add(cursor)
    else:
        raise Refused('analyst_run_unknown')

    if not matched_ids:
        return None
    if len(matched_ids) > 1:
        raise Refused('analyst_run_foreign')
    run_id = matched_ids[0]
    try:
        shown = _local_call(native, 'orchestration', 'run-show', '--id', run_id, '--full')
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        raise Refused('analyst_run_unknown') from None
    row = shown.get('run') if isinstance(shown, dict) else None
    if (not isinstance(row, dict) or row.get('id') != run_id
            or row.get('coordinator_handle') != analyst_handle
            or not RUN.fullmatch(run_id)
            or type(row.get('consumer_generation')) is not int or row['consumer_generation'] <= 0
            or row.get('legacy') not in (False, 0)):
        raise Refused('analyst_run_foreign' if isinstance(row, dict) and row.get('id') else 'analyst_run_unknown')
    return run_id, row['consumer_generation']


def _read_status_raw_bytes(path):
    """Read exact canonical bytes of a status file via O_NOFOLLOW; raises FileNotFoundError if absent."""
    from om_roles_thin import read_status_file
    from om_admin_store import canonical

    return canonical(read_status_file(path))


def retitle_analyst(analyst_handle, topic_title, *, native=None, pod_state_home=None):
    """Replace only the display title on an exact live Lab Analyst's existing receipt."""
    from om_admin_store import canonical
    from om_redact import credential_literals
    from om_roles_thin import write_status_file

    if not isinstance(analyst_handle, str) or not HANDLE.fullmatch(analyst_handle):
        raise Refused('analyst_retitle_unverified')
    if not valid_analyst_topic_title(topic_title):
        raise Refused('analyst_topic_refused')

    director = _verified_director_caller(native)

    def snapshot():
        try:
            shown = _local_call(native, 'terminal', 'show', '--terminal', analyst_handle)
            ident = folder_terminal_identity(shown.get('terminal') if isinstance(shown, dict) else None)
            if (ident is None or ident['handle'] != analyst_handle
                    or not _separate_live_panes(director[0], ident['binding'])):
                raise Refused('analyst_retitle_unverified')
            placement = analyst_folder_placement(native, ident['binding'], require_repo_task=False)
            path = analyst_status_path(ident['worktree_path'], analyst_handle, workspace_id=ident['worktree_id'])
            record, raw = _read_folder_status_record(path)
            proof = _prove_folder_analyst_seat(record, ident, pod_state_home=pod_state_home)
            if proof is None:
                raise Refused('analyst_retitle_unverified')
            run = _read_target_analyst_run(native, analyst_handle)
            if run != (record['run'], record['run_generation']):
                raise Refused('analyst_retitle_unverified')
        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired, RecursionError):
            raise Refused('analyst_retitle_unverified') from None
        lab = (placement['lab_workspace_id'], placement['lab_instance_id'])
        return ident, lab, path, record, raw, proof

    initial = snapshot()
    ident, _, path, record, raw, _ = initial
    with _analyst_workspace_lock(ident['worktree_id'], create=False) as directory:
        if snapshot() != initial:
            raise Refused('analyst_retitle_conflict')
        with os.scandir(directory) as entries:
            for i, entry in enumerate(entries):
                if (i >= _FOLDER_STATUS_MAX_ENTRIES
                        or (entry.name.endswith('.analyst') and entry.name != path.name)):
                    raise Refused('analyst_retitle_conflict')
        if _verified_director_caller(native) != director:
            raise Refused('director_authority_required')

        if _read_folder_status_record(path, expected_directory=directory)[1] != raw:
            raise Refused('analyst_retitle_conflict')
        changed = record.get('topic_title') != topic_title
        if changed:
            payload = canonical(dict(record, topic_title=topic_title))
            if len(payload) > _FOLDER_STATUS_MAX_BYTES or credential_literals(payload.decode()):
                raise Refused('analyst_topic_refused')

            def publish(current_directory, temp):
                # Check the actual write directory and receipt after the writer stages the payload.
                if (not os.path.samestat(os.fstat(directory), os.fstat(current_directory))
                        or _read_folder_status_entry(current_directory, path.name)[1] != raw):
                    raise Refused('analyst_retitle_conflict')
                os.replace(temp, path.name, src_dir_fd=current_directory, dst_dir_fd=current_directory)

            write_status_file(path, payload, publish=publish)
    return {'ok': True, 'analyst_handle': analyst_handle, 'changed': changed}


def bind_designer(analyst_handle, designer_handle, *, legacy_analyst=False, native=None,
                  verify_protected=None, standing_reader=None, pod_runner=_run_pod,
                  pod_state_home=None):
    """Director-authorized source-native binding of an existing Designer terminal to an existing Analyst.

    Supports both:
    - Folder Analysts inside the permanent local Analysts project (`ROOT/<repo>/<task-slug>/`) with a
      same-folder Designer pane (`topology='same_folder'`).
    - Pre-migration legacy Git-worktree Analysts under a proved live standing Lead/Director parent
      with child_worktree or same_worktree Designer seats (read/bind compatibility during migration).
    """
    from om_orca_names import ORCA_SNAPSHOT_LIMIT

    if (not isinstance(analyst_handle, str) or not HANDLE.fullmatch(analyst_handle)
            or not isinstance(designer_handle, str) or not HANDLE.fullmatch(designer_handle)
            or analyst_handle == designer_handle):
        raise Refused('designer_bind_invalid')

    def _snapshot():
        director_binding, director_run = _verified_director_caller(native, verify_protected=verify_protected)
        if director_binding['handle'] in (analyst_handle, designer_handle):
            raise Refused('designer_bind_invalid')
        try:
            a_shown = _local_call(native, 'terminal', 'show', '--terminal', analyst_handle)
            d_shown = _local_call(native, 'terminal', 'show', '--terminal', designer_handle)
        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
            raise Refused('designer_bind_invalid') from None
        analyst_raw = a_shown.get('terminal') if isinstance(a_shown, dict) else None
        designer_raw = d_shown.get('terminal') if isinstance(d_shown, dict) else None
        if not isinstance(analyst_raw, dict) or not isinstance(designer_raw, dict):
            raise Refused('designer_bind_invalid')
        analyst_binding = analyst_terminal_binding(analyst_raw)
        designer_binding = analyst_terminal_binding(designer_raw)
        if (analyst_binding['handle'] != analyst_handle or designer_binding['handle'] != designer_handle
                or not _separate_live_panes(designer_binding, analyst_binding)):
            raise Refused('designer_bind_invalid')

        if _is_under_analysts_root(analyst_binding['worktreePath']):
            fp = analyst_folder_placement(native, analyst_binding, require_repo_task=False)
            if (designer_binding['worktreeId'] != analyst_binding['worktreeId']
                    or designer_binding['worktreePath'] != analyst_binding['worktreePath']):
                raise Refused('designer_placement_unproved')
            analyst_placement_vec = fp['placement']
            analyst_parent_id = f"folder:{fp['analysts_project_id']}"
            analyst_standing_parent = None
            verified_analyst = read_analyst_launch(analyst_raw, analyst_placement_vec, analyst_parent_id)
            if verified_analyst is None:
                _try_auto_relink_analyst(native, fp['workspace_instance_id'], beside=(designer_binding,))
                verified_analyst = read_analyst_launch(analyst_raw, analyst_placement_vec, analyst_parent_id)
            analyst_path = analyst_status_path(
                analyst_binding['worktreePath'], analyst_binding['handle'],
                workspace_id=analyst_binding['worktreeId'],
            )
            if verified_analyst is None:
                raise Refused('analyst_launch_unverified')
            validated = _valid_folder_analyst_record(verified_analyst, binding=analyst_binding, fp=fp)
            if validated is None:
                raise Refused('analyst_launch_unverified')
            rec_repo, rec_task = validated
            if not _analyst_folder_display_matches(
                fp['workspace'].get('displayName'), rec_repo, rec_task, allow_legacy_composite=True,
            ):
                raise Refused('analyst_workspace_invalid')
            validate_optional_analyst_notes_dir(rec_repo, rec_task)
            try:
                analyst_record_bytes = _read_status_raw_bytes(analyst_path)
            except (OSError, ValueError):
                raise Refused('analyst_launch_unverified') from None
            live_run = _read_target_analyst_run(native, analyst_handle)
            if live_run is None:
                raise Refused('analyst_run_unknown', detail='Folder Analyst has no live native Run; bind refused.')
            expected_run = (verified_analyst['run'], verified_analyst['run_generation'])
            if live_run != expected_run:
                raise Refused('analyst_run_foreign')
            analyst_run = expected_run
            wt_str = analyst_binding['worktreePath']
            expected_obj = analyst_objective_id(
                wt_str, analyst_objective_binding(verified_analyst, analyst_binding), expected_run[0],
                task=rec_task, workspace_id=fp['workspace_id'],
            )
            if verified_analyst['objective'] != expected_obj:
                raise Refused(
                    'analyst_launch_unverified',
                    detail='Folder Analyst record objective does not match this seat\'s native binding.',
                )
            expected_repo_ns = f"folder-{fp['analysts_project_id']}"
            pod_rows = _list_pod_objectives(wt_str, pod_runner)
            for row in pod_rows:
                if _row_is_ambiguous_folder_problem(
                    row, obj_id=expected_obj, wt_str=wt_str, folder_mode=True,
                    expected_repo_ns=expected_repo_ns,
                ):
                    raise Refused('analyst_pod_open_failed')
            run_matches = [row for row in pod_rows if row.problem is None and row.run == expected_run[0]]
            obj_matches = [row for row in pod_rows if row.problem is None and row.objective == expected_obj]
            if not obj_matches and not run_matches:
                _refuse_missing_analyst_objective(
                    wt_str, expected_obj, expected_run[0], fp, pod_runner,
                    director_bind=True, pod_state_home=pod_state_home,
                )
            if (len(run_matches) != 1 or obj_matches != run_matches
                    or run_matches[0].repository != expected_repo_ns
                    or run_matches[0].worktree != wt_str
                    or run_matches[0].branch is not None
                    or run_matches[0].pr is not None
                    or run_matches[0].target != 'none'):
                raise Refused('analyst_pod_open_failed')
            persisted_binding = _verify_persisted_folder_objective_binding(
                repository=expected_repo_ns,
                obj_id=expected_obj,
                worktree=wt_str,
                run_id=expected_run[0],
                workspace_selector=fp['workspace_selector'],
                workspace_instance_id=fp['workspace_instance_id'],
                pod_state_home=pod_state_home,
                include_ended=True,
                refusal_code='analyst_pod_open_failed',
            )
            _require_open_analyst_objective(expected_obj, persisted_binding.get('state'))
            designer_placement_vec = [
                fp['workspace_instance_id'], analyst_binding['worktreeId'], fp['workspace_instance_id'],
            ]
            folder_meta = {
                'workspace_kind': 'folder',
                'analysts_project_id': fp['analysts_project_id'],
                'workspace_instance_id': fp['workspace_instance_id'],
                'studied_repo': rec_repo,
                'task_slug': rec_task,
            }
            folder_result_meta = {
                **folder_meta,
                'workspace_id': fp['workspace_id'],
                'workspace_selector': fp['workspace_selector'],
            }
            return {
                'director_binding': director_binding,
                'director_run': director_run,
                'analyst_binding': analyst_binding,
                'designer_binding': designer_binding,
                'analyst_placement_vec': analyst_placement_vec,
                'analyst_parent_id': analyst_parent_id,
                'analyst_standing_parent': analyst_standing_parent,
                'lab_lineage': (fp['lab_workspace_id'], fp['lab_instance_id']),
                'analyst_attestation': 'canonical_record',
                'analyst_legacy_topic': None,
                'analyst_record_bytes': analyst_record_bytes,
                'analyst_run': analyst_run,
                'analyst_objective': expected_obj,
                'analyst_pod_binding': persisted_binding,
                'designer_placement_vec': designer_placement_vec,
                'topology': 'same_folder',
                'folder_meta': folder_meta,
                'folder_result_meta': folder_result_meta,
            }

        # Legacy pre-migration Git worktree bind compatibility.
        _require_analyst_worktree(analyst_binding['worktreePath'])
        try:
            d_proj, _ = direct_worktree(designer_binding['worktreePath'])
        except (OSError, ValueError, KeyError, TypeError):
            raise Refused('designer_placement_unproved') from None
        if not _is_registered_repo(d_proj):
            raise Refused('designer_placement_unproved')

        try:
            inventory = _local_call(native, 'worktree', 'ps', '--limit', str(ORCA_SNAPSHOT_LIMIT))
        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
            raise Refused('analyst_placement_unknown') from None

        analyst_tree = None
        analyst_placement_vec = None
        analyst_parent_id = None
        analyst_standing_parent = None
        analyst_lab_linked = False
        for parent_kind in ('lead', 'director'):
            expected_parent = analyst_parent(parent_kind, analyst_binding['worktreePath'])
            tree, vec = analyst_workspace(analyst_binding, inventory, expected_parent['worktree'])
            if vec is not None:
                analyst_standing_parent = _verify_standing_parent(
                    expected_parent, native, vec[1], standing_reader=standing_reader,
                )
                analyst_tree = tree
                analyst_placement_vec = vec
                analyst_parent_id = f"role:{expected_parent['project']}/{expected_parent['role']}"
                break
        if analyst_tree is None or analyst_placement_vec is None:
            tree, vec, lab_parent_id = _analyst_lab_legacy_workspace(analyst_binding, inventory, native)
            if vec is not None:
                analyst_tree = tree
                analyst_placement_vec = vec
                analyst_parent_id = lab_parent_id
                analyst_lab_linked = True
        if analyst_tree is None or analyst_placement_vec is None:
            raise Refused('analyst_placement_unknown')

        verified_analyst = read_analyst_launch(analyst_raw, analyst_placement_vec, analyst_parent_id)
        analyst_path = analyst_status_path(analyst_binding['worktreePath'], analyst_binding['handle'])
        analyst_attestation = 'canonical_record'
        analyst_legacy_topic = None
        if verified_analyst is not None:
            try:
                analyst_record_bytes = _read_status_raw_bytes(analyst_path)
            except (OSError, ValueError):
                raise Refused('analyst_launch_unverified') from None
        else:
            if not legacy_analyst:
                raise Refused('analyst_launch_unverified')
            try:
                _read_status_raw_bytes(analyst_path)
            except FileNotFoundError:
                analyst_record_bytes = None
            except (OSError, ValueError):
                raise Refused('analyst_launch_unverified') from None
            else:
                raise Refused('analyst_launch_unverified')
            analyst_legacy_topic = analyst_workspace_topic(analyst_tree)
            if analyst_legacy_topic is None and analyst_lab_linked:
                parsed_label = parse_analyst_folder_display(analyst_tree.get('displayName'))
                if parsed_label is not None:
                    analyst_legacy_topic = analyst_folder_display(*parsed_label)
            if analyst_legacy_topic is None:
                raise Refused('analyst_placement_unknown')
            analyst_attestation = 'director_legacy'

        live_run = _read_target_analyst_run(native, analyst_handle)
        analyst_run = None
        if verified_analyst is not None and 'run' in verified_analyst:
            expected_run = (verified_analyst['run'], verified_analyst['run_generation'])
            if live_run != expected_run:
                raise Refused('analyst_run_foreign')
            analyst_run = expected_run
        elif live_run is not None:
            analyst_run = live_run

        _, designer_placement_vec, topology = designer_workspace(
            designer_raw, analyst_raw, inventory, allow_same_worktree=True,
        )
        if designer_placement_vec is None:
            raise Refused('designer_placement_unproved')

        return {
            'director_binding': director_binding,
            'director_run': director_run,
            'analyst_binding': analyst_binding,
            'designer_binding': designer_binding,
            'analyst_placement_vec': analyst_placement_vec,
            'analyst_parent_id': analyst_parent_id,
            'analyst_standing_parent': analyst_standing_parent,
            'analyst_attestation': analyst_attestation,
            'analyst_legacy_topic': analyst_legacy_topic,
            'analyst_record_bytes': analyst_record_bytes,
            'analyst_run': analyst_run,
            'designer_placement_vec': designer_placement_vec,
            'topology': topology,
            'folder_meta': None,
        }

    snap = _snapshot()
    analyst_binding = snap['analyst_binding']
    designer_binding = snap['designer_binding']
    director_binding = snap['director_binding']
    analyst_run = snap['analyst_run']
    designer_placement_vec = snap['designer_placement_vec']
    topology = snap['topology']
    analyst_attestation = snap['analyst_attestation']
    folder_meta = snap['folder_meta']

    record = {
        'schema': DESIGNER_RECORD_SCHEMA,
        'role': 'designer',
        'source': 'legacy_bind',
        'topology': topology,
        'analyst_attestation': analyst_attestation,
        'parent': 'analyst:' + analyst_binding['handle'],
        'parent_worktree': analyst_binding['worktreePath'],
        'parent_terminal': analyst_binding,
        'placement': designer_placement_vec,
        'terminal': designer_binding,
        'boot_id': boot_id(),
        'bound_by': 'director',
        'bound_by_handle': director_binding['handle'],
        **(folder_meta or {}),
    }
    if analyst_run is not None:
        record['parent_run'] = analyst_run[0]
        record['parent_run_generation'] = analyst_run[1]

    def revalidate_at_write():
        # Revalidate target terminals, workspace generations, full .analyst bytes/absence,
        # current Run/absence and standing Director authority before the final local ledger read.
        cur = _snapshot()
        if cur['analyst_binding'] != analyst_binding or cur['designer_binding'] != designer_binding:
            raise Refused('designer_bind_invalid')
        if (cur['analyst_placement_vec'] != snap['analyst_placement_vec']
                or cur['analyst_parent_id'] != snap['analyst_parent_id']
                or cur['analyst_standing_parent'] != snap['analyst_standing_parent']
                or cur.get('lab_lineage') != snap.get('lab_lineage')
                or cur['designer_placement_vec'] != designer_placement_vec
                or cur['topology'] != topology
                or cur['folder_meta'] != folder_meta):
            raise Refused('designer_placement_unproved')
        if (cur['analyst_attestation'] != analyst_attestation
                or cur['analyst_record_bytes'] != snap['analyst_record_bytes']):
            raise Refused('analyst_launch_unverified')
        if cur['analyst_legacy_topic'] != snap['analyst_legacy_topic']:
            raise Refused('analyst_placement_unknown')
        if cur['analyst_run'] != analyst_run:
            raise Refused('analyst_run_foreign')
        if (cur.get('analyst_objective') != snap.get('analyst_objective')
                or cur.get('analyst_pod_binding') != snap.get('analyst_pod_binding')):
            raise Refused('analyst_pod_open_failed')
        cur_director, cur_director_run = _verified_director_caller(native, verify_protected=verify_protected)
        if cur_director != director_binding or cur_director_run != snap['director_run']:
            raise Refused('director_authority_required')
        if folder_meta is not None:
            objective_id = snap['analyst_objective']
            binding = _verify_persisted_folder_objective_binding(
                repository=f"folder-{folder_meta['analysts_project_id']}",
                obj_id=objective_id,
                worktree=analyst_binding['worktreePath'],
                run_id=analyst_run[0],
                workspace_selector=snap['analyst_pod_binding']['workspace_id'],
                workspace_instance_id=folder_meta['workspace_instance_id'],
                pod_state_home=pod_state_home,
                include_ended=True,
            )
            _require_open_analyst_objective(objective_id, binding.get('state'))

    path = designer_status_path(
        designer_binding['worktreePath'], designer_binding['handle'],
        workspace_id=designer_binding['worktreeId'],
    )
    already_bound = _publish_designer_record(path, record, revalidate=revalidate_at_write)
    return {
        'ok': True,
        'already_bound': already_bound,
        'schema': DESIGNER_RECORD_SCHEMA,
        'role': 'designer',
        'source': 'legacy_bind',
        'topology': topology,
        'analyst_attestation': analyst_attestation,
        'parent': record['parent'],
        'analyst_handle': analyst_binding['handle'],
        'designer_handle': designer_binding['handle'],
        'placement': designer_placement_vec,
        'record_path': str(path),
        **(snap.get('folder_result_meta') or folder_meta or {}),
        **({'parent_run': analyst_run[0], 'parent_run_generation': analyst_run[1]} if analyst_run else {}),
    }


@contextlib.contextmanager
def _designer_dispatch_lock(worktree, analyst_handle, *, workspace_id=None):
    """Serialize Designer read/check/conditionally-dispatch per Analyst seat so concurrency never spawns twice."""
    from om_roles_thin import status_directory

    lock_path = analyst_status_path(
        worktree, analyst_handle, workspace_id=workspace_id,
    ).with_suffix('.designer-dispatch.lock')
    directory = status_directory(lock_path.parent, create=True)
    fd = None
    try:
        fd = os.open(lock_path.name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=directory)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused(
                'designer_dispatch_failed',
                detail='Another Designer dispatch is already in progress for this Analyst seat; wait and inspect `pod status --json`.',
            ) from None
        yield
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        os.close(directory)


def _valid_profile_name(value):
    return isinstance(value, str) and PROFILE_NAME.fullmatch(value) is not None


def _pod_profile_role(declaration):
    """Extract the base Pod role token from a `pod config --json` profile declaration."""
    if not isinstance(declaration, str):
        return None
    tokens = declaration.split()
    if not tokens:
        return None
    role = tokens[0].split('+', 1)[0]
    return role or None


def _valid_designer_route(value):
    """Validate an explicit canonical AGENT/MODEL/EFFORT route for `om-coordinator-launch designer --route`."""
    import om_agents
    from om_pod_reads import LABEL

    if not isinstance(value, str) or not LABEL.fullmatch(value):
        return False
    return value.split('/', 1)[0] in om_agents.AGENTS


def _is_designer_default_route(value):
    """Return True iff `value` is an allowed default Designer route (`codex/gpt-6.3-astra/high`, `claude/*`, or `antigravity/claude-*`)."""
    from om_pod_reads import LABEL

    if not isinstance(value, str) or LABEL.fullmatch(value) is None:
        return False
    if value == DESIGNER_ASTRA_ROUTE:
        return True
    agent, model, _ = value.split('/', 2)
    return agent == 'claude' or (agent == 'antigravity' and model.startswith('claude-'))


def _valid_designer_reason(value):
    """Validate a bounded single-line printable non-secret reason stored in `.designer` and passed to Pod."""
    from om_redact import credential_literals

    if not isinstance(value, str):
        return False
    if (not value or value != value.strip() or len(value) > DESIGNER_REASON_MAX_CHARS
            or value.startswith('-') or '\0' in value
            or any(ch in '\r\n\t' for ch in value) or not value.isprintable()):
        return False
    return not credential_literals(value)


def _normalize_designer_reason(value):
    """Trim surrounding whitespace and validate a caller-supplied `--reason` string, returning clean text or None."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not _valid_designer_reason(cleaned):
        return None
    normalized = ' '.join(cleaned.split())
    return normalized if _valid_designer_reason(normalized) else None


def _format_assignment_route(route):
    """Format a Pod assignment route (canonical string or `{agent, model, effort}` dict) as `agent/model/effort`."""
    if isinstance(route, str):
        text = route.strip()
        return text or None
    if isinstance(route, dict):
        agent, model, effort = route.get('agent'), route.get('model'), route.get('effort')
        if (isinstance(agent, str) and agent and isinstance(model, str) and model
                and isinstance(effort, str) and effort):
            return f'{agent}/{model}/{effort}'
    return None


def _existing_designer_assignments(worktree, objective_row, fp, pod_runner):
    """Join Pod 0.23.5/0.23.6 `status --all` unaccepted bindings with `status --objective` assignment_records."""
    import om_pod_reads

    objective_id = objective_row.objective
    try:
        st = pod_runner(['status', '--objective', objective_id, '--json'], cwd=worktree)
    except (OSError, ValueError, Refused, subprocess.TimeoutExpired):
        raise Refused('designer_dispatch_failed', detail=f'Could not read Pod status for objective {objective_id}.') from None
    _verify_open_analyst_objective(st, worktree, objective_id, objective_row.run, fp)
    try:
        joined = om_pod_reads.unaccepted_assignments(objective_row, st)
    except om_pod_reads.Problem as exc:
        raise Refused('designer_dispatch_failed', detail=str(exc)) from None
    for row in joined:
        if row.get('role') not in (DESIGNER_PROFILE_ROLE, 'investigate', 'review'):
            raise Refused(
                'designer_dispatch_failed',
                detail=f"Pod did not report a valid role for unaccepted assignment {row['assignment']}.",
            )
    return [row for row in joined if row.get('role') == DESIGNER_PROFILE_ROLE]


def _confirm_designer_retention(native, designer_handle, *, task_id, dispatch_id, started_note):
    """Send explicit readiness/retention confirmation through the exact own active dispatch."""
    confirm_retry = str(uuid.uuid5(uuid.NAMESPACE_URL, f'ce-designer-confirm:{dispatch_id}:{task_id}'))
    body = (
        f'Retention confirmed for Designer seat (dispatch={dispatch_id}, task={task_id}). '
        'Proceed with design work; send status/reply updates and reserve worker_done only for '
        'Director-authorized closure.'
    )
    recovery = (
        f'{started_note} Retention is proved and `.designer` is published, but readiness confirmation failed; '
        f'run `orca orchestration send --environment local --to {designer_handle} --type status '
        f'--subject "Designer seat retained" --body "Retention confirmed for {dispatch_id}" '
        f'--task-id {task_id} --dispatch-id {dispatch_id} --json` without spawning a duplicate.'
    )
    try:
        reply = _local_call(
            native,
            'orchestration', 'send',
            '--to', designer_handle,
            '--type', 'status',
            '--subject', 'Designer seat retained',
            '--body', body,
            '--task-id', task_id,
            '--dispatch-id', dispatch_id,
            '--retry-request', confirm_retry,
            '--full',
        )
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        raise Refused('designer_confirmation_unproved', detail=recovery) from None
    if not isinstance(reply, dict):
        raise Refused('designer_confirmation_unproved', detail=recovery)
    lifecycle = reply.get('lifecycle') if isinstance(reply.get('lifecycle'), dict) else {}
    if lifecycle.get('action') == 'rejected':
        raise Refused('designer_confirmation_unproved', detail=recovery)
    if 'delivery' in reply and reply.get('state') != 'ready':
        raise Refused('designer_confirmation_unproved', detail=recovery)
    return True


def _preview_designer_default_route(worktree, *, cmd, full_spec, selected_profile, pod_runner):
    """Resolve the effective default Designer route via `pod dispatch --dry-run` before starting any worker.

    Requires exit 0 for a passing preview. When Pod reports `worker_cap` on `--dry-run`, validates the
    resolved route from `trace` and returns it so live `pod dispatch` still runs to register Pod's
    capacity wake (never calling live dispatch when the previewed route is disallowed).
    """
    preview_cmd = cmd[:-1] + ['--dry-run', '--json']
    rc = 0
    if pod_runner is _run_pod:
        try:
            rc, raw_bytes = _run_pod_raw(preview_cmd, cwd=worktree, stdin=full_spec, timeout=180)
            preview = _parse_pod_json_object(raw_bytes)
        except (OSError, ValueError, RecursionError, subprocess.TimeoutExpired):
            raise Refused('designer_dispatch_failed') from None
        if rc != 0 and not (isinstance(preview, dict) and preview.get('dry_run') is True):
            raise Refused('designer_dispatch_failed', detail=_pod_refusal_detail(preview))
    else:
        try:
            preview = pod_runner(preview_cmd, cwd=worktree, stdin=full_spec)
        except Refused as exc:
            raise Refused('designer_dispatch_failed', detail=exc.detail) from None
        except (OSError, ValueError, subprocess.TimeoutExpired):
            raise Refused('designer_dispatch_failed') from None
    if (not isinstance(preview, dict)
            or preview.get('dry_run') is not True
            or preview.get('role') != DESIGNER_PROFILE_ROLE
            or preview.get('profile') != selected_profile):
        raise Refused('designer_dispatch_failed', detail=_pod_refusal_detail(preview))
    if rc == 0 and preview.get('ok') is True and preview.get('pass') is True:
        preview_route = _format_assignment_route(preview.get('route'))
    else:
        refused = preview.get('refused') if isinstance(preview.get('refused'), dict) else {}
        if (preview.get('ok') is not False or preview.get('pass') is not False
                or refused.get('code') != 'worker_cap'):
            raise Refused('designer_dispatch_failed', detail=_pod_refusal_detail(preview))
        trace = preview.get('trace') if isinstance(preview.get('trace'), list) else []
        selected = [
            step.get('route') for step in trace
            if isinstance(step, dict) and step.get('status') == 'selected' and isinstance(step.get('route'), str)
        ]
        if len(selected) != 1:
            raise Refused('designer_dispatch_failed', detail=_pod_refusal_detail(preview))
        preview_route = _format_assignment_route(selected[0])
    if not preview_route or not _valid_designer_route(preview_route):
        raise Refused(
            'designer_route_refused',
            detail=f'Pod dry-run did not resolve a valid route for profile `{selected_profile}`.',
        )
    if not _is_designer_default_route(preview_route):
        raise Refused(
            'designer_route_refused',
            detail=(f'Default Designer launches must run on `{DESIGNER_ASTRA_ROUTE}`, direct Claude, or '
                    f'`antigravity/claude-*`; profile `{selected_profile}` resolved to {preview_route}.'),
        )
    return preview_route


def _worker_show_proves_stopped(reply, dispatch_id):
    """Return True iff `worker-show --full` proves the exact Dispatch is stopped or released."""
    if not isinstance(reply, dict):
        return False
    disp = reply.get('dispatch') if isinstance(reply.get('dispatch'), dict) else {}
    if disp.get('id') != dispatch_id:
        return False
    worker = reply.get('worker') if isinstance(reply.get('worker'), dict) else {}
    tr = reply.get('terminalResource') if isinstance(reply.get('terminalResource'), dict) else {}
    return (
        worker.get('state') == 'stopped'
        or disp.get('status') in ('stopped', 'cancelled', 'failed', 'completed')
        or tr.get('releaseState') in ('released', 'releasing')
    )


def _stop_and_discard_mismatched_designer(native, pod_runner, worktree, *, bound_objective,
                                          assignment_id, dispatch_id):
    """Stop + settle a verified route-mismatched Designer worker, reconciling timeouts and transient errors."""
    stop_retry = str(uuid.uuid5(uuid.NAMESPACE_URL, f'ce-designer-mismatch-stop:{dispatch_id}'))
    stopped = False
    try:
        _local_call(
            native, 'orchestration', 'worker-stop', '--dispatch', dispatch_id,
            '--retry-request', stop_retry, '--full',
        )
        stopped = True
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        try:
            shown = _local_call(native, 'orchestration', 'worker-show', '--dispatch', dispatch_id, '--full')
            stopped = _worker_show_proves_stopped(shown, dispatch_id)
        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
            stopped = False
    if not stopped:
        return (
            False,
            f'Stop of dispatch={dispatch_id} was not confirmed; run '
            f'`orca orchestration worker-stop --environment local --dispatch {dispatch_id} --full --json` '
            f'and then `pod accept {assignment_id} --objective {bound_objective} --discarded --json`.',
        )

    accept_cmd = [
        'accept', assignment_id, '--objective', bound_objective, '--discarded',
        '--why', 'Designer effective route mismatch', '--json',
    ]
    for _ in range(2):
        try:
            pod_runner(accept_cmd, cwd=worktree)
            return True, f'Stopped dispatch={dispatch_id} and discarded assignment={assignment_id}.'
        except (OSError, ValueError, Refused, subprocess.TimeoutExpired):
            continue
    try:
        st = pod_runner(['status', '--objective', bound_objective, '--json'], cwd=worktree)
        recs = st.get('assignment_records') if isinstance(st, dict) else None
        if isinstance(recs, list):
            for rec in recs:
                if (isinstance(rec, dict) and rec.get('assignment') == assignment_id
                        and isinstance(rec.get('events'), list)
                        and any(isinstance(ev, dict) and ev.get('kind') == 'accepted' for ev in rec['events'])):
                    return True, f'Stopped dispatch={dispatch_id} and confirmed assignment={assignment_id} settled.'
    except (OSError, ValueError, Refused, subprocess.TimeoutExpired):
        pass
    return (
        False,
        f'Stopped dispatch={dispatch_id}, but settlement of assignment={assignment_id} was not confirmed; '
        f'run `pod accept {assignment_id} --objective {bound_objective} --discarded --json`.',
    )


def _verify_designer_effective_route(worktree, *, bound_objective, run_id, fp, assignment_id,
                                     task_id, dispatch_id, selected_profile, clean_title,
                                     selected_route, started_note, pod_runner, native=None):
    """Verify exact objective/run/assignment effective identity via typed Pod status before persisting or confirming."""
    import om_pod_reads

    try:
        st = pod_runner(['status', '--objective', bound_objective, '--json'], cwd=worktree)
    except (OSError, ValueError, Refused, subprocess.TimeoutExpired):
        raise Refused(
            'designer_route_refused',
            detail=f'{started_note} Could not read typed Pod status to verify observed effective route.',
        ) from None

    if (not isinstance(st, dict)
            or st.get('objective') != bound_objective
            or st.get('state') != 'open'
            or st.get('run') != run_id
            or st.get('worktree') != str(worktree)
            or st.get('workspace_kind') != 'folder'
            or st.get('workspace_id') != fp['workspace_selector']
            or st.get('workspace_instance_id') != fp['workspace_instance_id']
            or st.get('delivery') != 'none'):
        raise Refused(
            'designer_route_refused',
            detail=f'{started_note} Typed Pod status did not match objective {bound_objective} and Run {run_id}.',
        )

    try:
        listed = _list_pod_objectives(worktree, pod_runner)
        objective_rows = [
            row for row in listed
            if row.problem is None
            and row.objective == bound_objective
            and row.repository == f"folder-{fp['analysts_project_id']}"
            and row.worktree == str(worktree)
            and row.run == run_id
            and row.branch is None and row.pr is None and row.target == 'none'
        ]
        joined = om_pod_reads.unaccepted_assignments(objective_rows[0], st) if len(objective_rows) == 1 else []
    except (Refused, om_pod_reads.Problem):
        joined = []
    if not any(
        (row['assignment'], row['task'], row['dispatch']) == (assignment_id, task_id, dispatch_id)
        for row in joined
    ):
        raise Refused(
            'designer_route_refused',
            detail=f'{started_note} Pod status did not bind the started assignment to this Task and Dispatch.',
        )

    raw_records = st.get('assignment_records')
    if not isinstance(raw_records, list) or len(raw_records) > om_pod_reads.ROWS:
        raise Refused(
            'designer_route_refused',
            detail=f'{started_note} Typed Pod status did not include valid assignment_records.',
        )
    matches = [rec for rec in raw_records if isinstance(rec, dict) and rec.get('assignment') == assignment_id]
    if len(matches) != 1:
        raise Refused(
            'designer_route_refused',
            detail=f'{started_note} Typed Pod status did not identify started assignment {assignment_id}.',
        )
    rec = matches[0]
    events = rec.get('events')
    events_ok = (
        isinstance(events, list) and len(events) <= 256
        and all(isinstance(ev, dict) for ev in events)
        and any(ev.get('kind') == 'dispatched' for ev in events)
        and not any(ev.get('kind') in ('accepted', 'void', 'voided') for ev in events)
    )
    rec_task = rec.get('task')
    rec_dispatch = rec.get('dispatch')
    if (rec.get('void') is not False
            or rec.get('role') != DESIGNER_PROFILE_ROLE
            or rec.get('profile') != selected_profile
            or (rec.get('title') or '').strip() != clean_title
            or not events_ok
            or (rec_task is not None and rec_task != task_id)
            or (rec_dispatch is not None and rec_dispatch != dispatch_id)):
        raise Refused(
            'designer_route_refused',
            detail=f'{started_note} Typed Pod status did not prove started Designer assignment {assignment_id}.',
        )

    ok, eff = om_pod_reads.assignment_effective_route(st, assignment_id)
    effective_route = _format_assignment_route(eff) if ok and isinstance(eff, dict) else None
    if not effective_route or not _valid_designer_route(effective_route):
        raise Refused(
            'designer_route_refused',
            detail=f'{started_note} Pod did not observe a valid effective route for assignment {assignment_id}.',
        )
    if selected_route is not None:
        if effective_route != selected_route:
            _, cleanup_note = _stop_and_discard_mismatched_designer(
                native, pod_runner, worktree,
                bound_objective=bound_objective, assignment_id=assignment_id, dispatch_id=dispatch_id,
            )
            raise Refused(
                'designer_route_refused',
                detail=(f'{started_note} Pod observed effective route {effective_route} instead of '
                        f'requested {selected_route}. {cleanup_note}'),
            )
    elif not _is_designer_default_route(effective_route):
        _, cleanup_note = _stop_and_discard_mismatched_designer(
            native, pod_runner, worktree,
            bound_objective=bound_objective, assignment_id=assignment_id, dispatch_id=dispatch_id,
        )
        raise Refused(
            'designer_route_refused',
            detail=(f'{started_note} Default Designer launches must run on `{DESIGNER_ASTRA_ROUTE}`, direct Claude, or '
                    f'`antigravity/claude-*`, observed effective route {effective_route}. {cleanup_note}'),
        )
    return effective_route


def dispatch_designer(worktree, title, *, spec=None, spec_file=None, profile=DESIGNER_PROFILE,
                      route=None, reason=None, name=None, objective=None, startup_shell=None, native=None,
                      pod_runner=_run_pod, pod_state_home=None):
    """Start a retained Designer seat inside a verified canonical folder Analyst workspace.

    Gates on Pod's read-only `capabilities.folder_no_delivery=true` before side effects, keeps
    default Designer launches on `codex/gpt-6.3-astra/high` (`ui-design`), direct Claude (`claude/*`),
    or Antigravity Claude (`antigravity/claude-*`) (never overriding an incompatible owner Pin), forwards
    explicit `--route AGENT/MODEL/EFFORT --reason TEXT` overrides, dispatches via a configured Pod
    `implement` profile (default `ui-design`) with the Analyst's verified native Orca folder selector
    (never `new-child`), proves active Orca `worker-keep-open` retention + exact same-folder native
    placement, publishes the validated `.designer` record, and sends explicit readiness confirmation on
    the exact dispatch.
    """
    if not _valid_profile_name(profile):
        raise Refused('designer_profile_unknown')
    selected_profile = profile
    if (route is None) != (reason is None):
        raise ValueError('Provide --route and --reason together.')
    selected_route = None
    selected_reason = None
    if route is not None:
        if not _valid_designer_route(route):
            raise Refused(
                'designer_route_refused',
                detail='Expected canonical --route AGENT/MODEL/EFFORT.',
            )
        selected_reason = _normalize_designer_reason(reason)
        if selected_reason is None:
            raise Refused(
                'designer_route_refused',
                detail=f'Provide a non-empty single-line non-secret --reason (up to {DESIGNER_REASON_MAX_CHARS} characters).',
            )
        selected_route = route
    if not isinstance(title, str) or not title.strip() or title.strip().startswith('-') or len(title.strip()) > 120:
        raise ValueError('Invalid Designer title.')
    clean_title = title.strip()
    if bool(spec) == bool(spec_file):
        raise ValueError('Provide exactly one of --spec or --spec-file.')
    analyst_binding, run_binding, fp, _, objective_row, cfg = _verified_analyst_seat(
        worktree, native, pod_runner=pod_runner, objective=objective, pod_state_home=pod_state_home,
    )
    bound_objective = objective_row.objective
    profiles = cfg.get('profiles') if isinstance(cfg, dict) else None
    profile_decl = profiles.get(selected_profile) if isinstance(profiles, dict) else None
    if _pod_profile_role(profile_decl) != DESIGNER_PROFILE_ROLE:
        raise Refused('designer_profile_unknown')

    raw_pinned = cfg.get('pinned') if isinstance(cfg, dict) else None
    pinned_route = raw_pinned.strip() if isinstance(raw_pinned, str) and raw_pinned.strip() else None
    pinned_label = pinned_route if pinned_route and _valid_designer_route(pinned_route) else 'configured'
    # Pod overlays (`profile`, `review-family`) never modify `pinned` and never bypass a Pin, so base Pin
    # prechecks match Pod semantics; `pod config --json` reports base profiles without overlays, so default
    # launches preview the effective route with `pod dispatch --dry-run` (no `--exclude-agent` on `implement`
    # profiles) before starting a worker, then verify the observed effective route via typed Pod status.
    if selected_route is not None:
        if pinned_route is not None and pinned_route != selected_route:
            raise Refused(
                'designer_route_refused',
                detail=(f'Pod Pin is {pinned_label}; --route {selected_route} cannot be used while that Pin is set. '
                        'Clear the Pin in `pod models` or pass the pinned route.'),
            )
    elif pinned_route is not None and not _is_designer_default_route(pinned_route):
        raise Refused(
            'designer_route_refused',
            detail=(f'Pod Pin {pinned_label} is outside `{DESIGNER_ASTRA_ROUTE}`, direct Claude, and '
                    f'`antigravity/claude-*`; default Designer launches stay on `{DESIGNER_ASTRA_ROUTE}`, '
                    'direct Claude, or `antigravity/claude-*`. Clear the Pin in `pod models` or '
                    'pass --route AGENT/MODEL/EFFORT --reason TEXT.'),
        )

    if spec is not None:
        raw_spec = str(spec)
    else:
        try:
            raw_spec = pathlib.Path(spec_file).read_text(encoding='utf-8')
        except OSError:
            raise ValueError('Could not read Designer spec file.') from None
    full_spec = DESIGNER_PERMANENT_BRIEF_HEADER + raw_spec

    with _designer_dispatch_lock(worktree, analyst_binding['handle'], workspace_id=fp['workspace_id']):
        startup = _startup_shell_snapshot(native, startup_shell, fp['workspace'])
        # Re-read authoritative `status --all` and persisted folder log inside the per-seat lock.
        expected_repo_ns = f"folder-{fp['analysts_project_id']}"
        fresh_rows = _list_pod_objectives(worktree, pod_runner)
        fresh_matches = [
            row for row in fresh_rows
            if row.problem is None
            and row.objective == bound_objective
            and row.repository == expected_repo_ns
            and row.worktree == str(worktree)
            and row.run == run_binding[0]
            and row.branch is None
            and row.pr is None
            and row.target == 'none'
        ]
        if len(fresh_matches) != 1:
            if not any(row.objective == bound_objective for row in fresh_rows):
                _refuse_missing_analyst_objective(worktree, bound_objective, run_binding[0], fp, pod_runner)
            raise Refused('analyst_pod_open_failed')
        _verify_persisted_folder_objective_binding(
            repository=expected_repo_ns,
            obj_id=bound_objective,
            worktree=str(worktree),
            run_id=run_binding[0],
            workspace_selector=fp['workspace_selector'],
            workspace_instance_id=fp['workspace_instance_id'],
            pod_state_home=pod_state_home,
            refusal_code='analyst_pod_open_failed',
        )
        objective_row = fresh_matches[0]

        dispatched = None
        verified_reason = selected_reason
        for existing in _existing_designer_assignments(worktree, objective_row, fp, pod_runner):
            ex_id = existing.get('assignment')
            ex_disp = existing.get('dispatch')
            ex_task = existing.get('task')
            ex_profile = existing.get('profile')
            ex_title = (existing.get('title') or '').strip()
            if ex_disp:
                raise Refused(
                    'designer_dispatch_failed',
                    detail=(f'Existing Designer assignment {ex_id} profile={ex_profile} task={ex_task} dispatch={ex_disp} is already active on '
                            f'{bound_objective}; inspect `pod status --objective {bound_objective} --json` and '
                            f'`orca orchestration worker-show --environment local --dispatch {ex_disp} --full --json` '
                            f'instead of spawning a duplicate.'),
                )
            if isinstance(ex_id, str) and ex_id:
                persisted_asg = _verify_persisted_folder_objective_binding(
                    repository=expected_repo_ns,
                    obj_id=bound_objective,
                    worktree=str(worktree),
                    run_id=run_binding[0],
                    workspace_selector=fp['workspace_selector'],
                    workspace_instance_id=fp['workspace_instance_id'],
                    assignment=ex_id,
                    pod_state_home=pod_state_home,
                    refusal_code='designer_dispatch_failed',
                ).get('assignment')
                ledger_title = (persisted_asg.get('title') or '').strip() if isinstance(persisted_asg, dict) else ''
                ledger_profile = persisted_asg.get('profile') if isinstance(persisted_asg, dict) else None
                ledger_route = _format_assignment_route(persisted_asg.get('route')) if isinstance(persisted_asg, dict) else None
                ledger_reason = persisted_asg.get('reason') if isinstance(persisted_asg, dict) else None
                ex_route = _format_assignment_route(existing.get('requested_route'))
                if (not isinstance(persisted_asg, dict)
                        or persisted_asg.get('id') != ex_id
                        or persisted_asg.get('role') != DESIGNER_PROFILE_ROLE
                        or persisted_asg.get('void') is not False
                        or persisted_asg.get('accepted') is not False
                        or persisted_asg.get('dispatch') is not None
                        or not ledger_route or not _valid_designer_route(ledger_route)
                        or (ex_route is not None and ex_route != ledger_route)
                        or ex_title != ledger_title
                        or ex_profile != ledger_profile
                        or (ledger_reason is not None and not _valid_designer_reason(ledger_reason))):
                    raise Refused(
                        'designer_dispatch_failed',
                        detail=(f'Pending Designer assignment {ex_id} on {bound_objective} could not be verified '
                                f'from the folder ledger; inspect `pod status --objective {bound_objective} --json` '
                                f'before retrying.'),
                    )
                pending_route = ex_route or ledger_route
                safe_pending_profile = ex_profile if _valid_profile_name(ex_profile) else 'unknown'
                safe_pending_route = pending_route if _valid_designer_route(pending_route) else 'unknown'
                pending_route_mismatch = (
                    (selected_route is not None and pending_route != selected_route)
                    or (selected_route is None and not _is_designer_default_route(pending_route))
                )
                if (ex_title != clean_title
                        or ex_profile != selected_profile
                        or pending_route_mismatch
                        or ledger_reason != selected_reason):
                    raise Refused(
                        'designer_dispatch_failed',
                        detail=(f'Pending Designer assignment {ex_id} profile={safe_pending_profile} '
                                f'route={safe_pending_route} on {bound_objective} does not match this request '
                                f'(profile={selected_profile}'
                                f'{f", route={selected_route}" if selected_route else ""}); '
                                f'pending recovery was left untouched. Retry with matching title, profile, '
                                f'route, and reason, or inspect `pod status --objective {bound_objective} --json`.'),
                    )
                try:
                    settled = pod_runner(
                        ['dispatch', '--objective', bound_objective, '--retry', ex_id, '--json'],
                        cwd=worktree,
                    )
                except Refused as exc:
                    raise Refused(
                        'designer_dispatch_failed',
                        detail=exc.detail or f'Run `pod dispatch --objective {bound_objective} --retry {ex_id}` before retrying.',
                    ) from None
                except (OSError, ValueError, subprocess.TimeoutExpired):
                    raise Refused(
                        'designer_dispatch_failed',
                        detail=f'Could not settle existing assignment {ex_id}; run `pod dispatch --objective {bound_objective} --retry {ex_id}`.',
                    ) from None
                if isinstance(settled, dict) and settled.get('void') is True:
                    continue
                if isinstance(settled, dict) and isinstance(settled.get('dispatch'), str) and settled['dispatch']:
                    settled_id = settled.get('assignment') or ex_id
                    settled_task = settled.get('task')
                    settled_dispatch = settled['dispatch']
                    settled_profile = settled.get('profile') or ex_profile
                    settled_route = _format_assignment_route(settled.get('route')) or pending_route
                    safe_settled_route = settled_route if settled_route and _valid_designer_route(settled_route) else 'unknown'
                    settled_route_mismatch = (
                        (selected_route is not None and settled_route != selected_route)
                        or (selected_route is None and not _is_designer_default_route(settled_route))
                    )
                    if (settled.get('already') is True
                            or settled_id != ex_id
                            or settled_profile != selected_profile
                            or settled_route_mismatch):
                        raise Refused(
                            'designer_dispatch_failed',
                            detail=(f'Recovered prior Designer assignment {ex_id} profile={settled_profile} '
                                    f'route={safe_settled_route} task={settled_task} '
                                    f'dispatch={settled_dispatch} does not match this request '
                                    f'(profile={selected_profile}'
                                    f'{f", route={selected_route}" if selected_route else ""}); '
                                    f'inspect `orca orchestration worker-show --environment local '
                                    f'--dispatch {settled_dispatch} --full --json` instead of spawning a duplicate.'),
                        )
                    dispatched = {
                        'assignment': settled_id,
                        'task': settled_task,
                        'dispatch': settled_dispatch,
                        'profile': settled_profile,
                        'route': settled_route,
                    }
                    verified_reason = ledger_reason
                    break
                raise Refused(
                    'designer_dispatch_failed',
                    detail=f'Existing Designer assignment {ex_id} is unsettled; run `pod dispatch --objective {bound_objective} --retry {ex_id}`.',
                )

        if dispatched is None:
            verified_reason = selected_reason
            title_words = ' '.join(clean_title.split())
            if any(re.search(rf'(?<![\w.-]){re.escape(label)}(?![\w-]|\.\w)', title_words, re.I)
                   for label in (fp['project'], fp['task'])):
                raise Refused('designer_title_repeated', detail=(
                    'Use --title for the design task alone. The workspace and chip show the task slug and repository.'))
            cmd = [
                'dispatch', '--objective', bound_objective, '--profile', selected_profile,
                '--worktree', fp['workspace_selector'], '--tab-role', 'Designer',
            ]
            if selected_route is not None:
                cmd += ['--route', selected_route, '--reason', selected_reason]
            cmd += ['--title', clean_title, '--spec-file', '-']
            if name:
                cmd += ['--name', str(name)]
            cmd.append('--json')
            if selected_route is None:
                _preview_designer_default_route(
                    worktree,
                    cmd=cmd,
                    full_spec=full_spec,
                    selected_profile=selected_profile,
                    pod_runner=pod_runner,
                )
            try:
                dispatched = pod_runner(cmd, cwd=worktree, stdin=full_spec)
            except Refused as exc:
                raise Refused('designer_dispatch_failed', detail=exc.detail) from None
            except (OSError, ValueError, subprocess.TimeoutExpired):
                raise Refused('designer_dispatch_failed') from None

        dispatch_id = dispatched.get('dispatch')
        assignment_id = dispatched.get('assignment')
        task_id = dispatched.get('task')
        if (not isinstance(dispatch_id, str) or not dispatch_id.strip()
                or not isinstance(assignment_id, str) or not assignment_id.strip()
                or not isinstance(task_id, str) or not task_id.strip()
                or dispatched.get('profile') != selected_profile):
            raise Refused('designer_dispatch_failed')

        started_note = f'Started assignment={assignment_id} task={task_id} dispatch={dispatch_id}; do not spawn a duplicate.'
        if 'reason' in dispatched:
            receipt_reason = dispatched.get('reason')
            if verified_reason is None or receipt_reason != verified_reason:
                raise Refused(
                    'designer_route_refused',
                    detail=f'{started_note} Pod dispatch receipt attribution did not match the requested override.',
                )
        route_val = _verify_designer_effective_route(
            worktree,
            bound_objective=bound_objective,
            run_id=run_binding[0],
            fp=fp,
            assignment_id=assignment_id,
            task_id=task_id,
            dispatch_id=dispatch_id,
            selected_profile=selected_profile,
            clean_title=clean_title,
            selected_route=selected_route,
            started_note=started_note,
            pod_runner=pod_runner,
            native=native,
        )
        # Never spawn a second Pod dispatch after this point; prove active durable keep-open on the exact Dispatch.
        keep_retry = str(uuid.uuid5(uuid.NAMESPACE_URL, f'ce-designer-keep-open:{dispatch_id}'))
        keep_reply = None
        keep_lost = False
        try:
            keep_reply = _local_call(
                native, 'orchestration', 'worker-keep-open', '--dispatch', dispatch_id,
                '--retry-request', keep_retry, '--full',
            )
        except (OSError, ValueError, subprocess.TimeoutExpired):
            keep_lost = True

        if not keep_lost and not _keep_open_proved(keep_reply, dispatch_id):
            raise Refused('designer_keep_open_unproved', detail=started_note)

        try:
            show_reply = _local_call(native, 'orchestration', 'worker-show', '--dispatch', dispatch_id, '--full')
        except (OSError, ValueError, subprocess.TimeoutExpired):
            raise Refused('designer_keep_open_unproved', detail=started_note) from None

        # On lost keep-open reply, if worker-show does not yet prove retention, retry idempotent keep-open once.
        if keep_lost and not _worker_show_retention_proved(show_reply, dispatch_id, task_id=task_id, run_id=run_binding[0]):
            try:
                retry_reply = _local_call(
                    native, 'orchestration', 'worker-keep-open', '--dispatch', dispatch_id,
                    '--retry-request', keep_retry, '--full',
                )
            except (OSError, ValueError, subprocess.TimeoutExpired):
                raise Refused('designer_keep_open_unproved', detail=started_note) from None
            if not _keep_open_proved(retry_reply, dispatch_id):
                raise Refused('designer_keep_open_unproved', detail=started_note)
            try:
                show_reply = _local_call(native, 'orchestration', 'worker-show', '--dispatch', dispatch_id, '--full')
            except (OSError, ValueError, subprocess.TimeoutExpired):
                raise Refused('designer_keep_open_unproved', detail=started_note) from None

        if not _worker_show_retention_proved(show_reply, dispatch_id, task_id=task_id, run_id=run_binding[0]):
            raise Refused('designer_keep_open_unproved', detail=started_note)

        designer_handle = _worker_terminal_handle(show_reply)
        if not designer_handle:
            raise Refused('designer_placement_unproved', detail=started_note)
        tr_worktree_id = (show_reply.get('terminalResource') or {}).get('worktreeId')

        try:
            designer_shown = _local_call(native, 'terminal', 'show', '--terminal', designer_handle)
            designer_raw = designer_shown.get('terminal') if isinstance(designer_shown, dict) else None
            if not isinstance(designer_raw, dict):
                raise Refused('designer_placement_unproved', detail=started_note)
            designer_binding = analyst_terminal_binding(designer_raw)
            _, des_vec, _, des_selector, des_inst, _, _ = analyst_folder_workspace(
                native, designer_binding,
                {'root': pathlib.Path(fp['analysts_root']), 'repo_id': fp['analysts_project_id']},
                repo=fp['project'], task=fp['task'], allow_legacy_display=True,
            )
        except Refused:
            raise Refused('designer_placement_unproved', detail=started_note) from None
        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
            raise Refused('designer_placement_unproved', detail=started_note) from None

        if (designer_binding['handle'] != designer_handle
                or not _separate_live_panes(designer_binding, analyst_binding)
                or designer_binding['worktreeId'] != analyst_binding['worktreeId']
                or designer_binding['worktreePath'] != analyst_binding['worktreePath']
                or des_inst != fp['workspace_instance_id']
                or des_vec[0] != fp['workspace_instance_id']
                or des_selector != fp['workspace_selector']):
            raise Refused('designer_placement_unproved', detail=started_note)
        if isinstance(tr_worktree_id, str) and tr_worktree_id and tr_worktree_id != designer_binding['worktreeId']:
            raise Refused('designer_placement_unproved', detail=started_note)

        topology = 'same_folder'
        placement_vec = [fp['workspace_instance_id'], analyst_binding['worktreeId'], fp['workspace_instance_id']]

        rec = {
            'schema': DESIGNER_RECORD_SCHEMA,
            'role': 'designer',
            'source': 'launched',
            'topology': topology,
            'workspace_kind': 'folder',
            'analysts_project_id': fp['analysts_project_id'],
            'workspace_instance_id': fp['workspace_instance_id'],
            'studied_repo': fp['project'],
            'task_slug': fp['task'],
            'parent': 'analyst:' + analyst_binding['handle'],
            'parent_worktree': analyst_binding['worktreePath'],
            'parent_terminal': analyst_binding,
            'parent_run': run_binding[0],
            'parent_run_generation': run_binding[1],
            'placement': placement_vec,
            'terminal': designer_binding,
            'boot_id': boot_id(),
            'profile': selected_profile,
            'assignment': assignment_id,
            'task': task_id,
            'dispatch': dispatch_id,
            **({'route': route_val} if isinstance(route_val, str) and route_val.strip() else {}),
            **({'reason': verified_reason} if verified_reason is not None else {}),
        }
        try:
            path = designer_status_path(
                designer_binding['worktreePath'], designer_binding['handle'],
                workspace_id=designer_binding['worktreeId'],
            )
            _publish_designer_record(path, rec)
            record_path = str(path)
        except (OSError, ValueError, KeyError, TypeError, Refused):
            raise Refused('designer_placement_unproved', detail=started_note) from None

        _confirm_designer_retention(
            native, designer_handle, task_id=task_id, dispatch_id=dispatch_id, started_note=started_note,
        )
        shell_closed, reason = _close_startup_shell(native, startup, fp['workspace'], analyst_binding, designer_binding)

        return {
            'ok': True,
            'role': 'designer',
            'profile': selected_profile,
            'topology': topology,
            'workspace_kind': 'folder',
            'analysts_project_id': fp['analysts_project_id'],
            'studied_repo': fp['project'],
            'task_slug': fp['task'],
            'workspace_id': fp['workspace_id'],
            'workspace_instance_id': fp['workspace_instance_id'],
            'workspace_selector': fp['workspace_selector'],
            'objective': bound_objective,
            'assignment': assignment_id,
            'task': task_id,
            'dispatch': dispatch_id,
            'route': route_val,
            **({'reason': verified_reason} if verified_reason is not None else {}),
            'run': run_binding[0],
            'retained': True,
            'confirmed': True,
            'startup_shell_closed': shell_closed,
            **({'startup_shell_kept_reason': reason} if reason is not None else {}),
            'terminal': designer_handle,
            'workspace_path': fp['workspace'].get('path'),
            'record_path': record_path,
        }


def _open_no_follow_evidence_file(worktree, file_path, *, evidence_dir=None, repo=None, task=None,
                                  max_bytes=PLAN_REVIEW_MAX_BYTES):
    """Validate and open a bounded regular non-symlink file inside the Analyst's exact evidence directory."""
    import om_core as c

    if (not isinstance(file_path, str) or not file_path.strip() or '\0' in file_path
            or not file_path.isprintable()):
        raise Refused('plan_path_refused')
    if repo is not None or task is not None:
        try:
            project, task_slug = _validate_repo_and_task(repo, task)
        except Refused:
            raise Refused('plan_path_refused') from None
    else:
        try:
            project, task_slug = direct_worktree(worktree)
        except (OSError, ValueError):
            raise Refused('plan_path_refused') from None
        if not _is_registered_repo(project):
            raise Refused('plan_path_refused')
    home_root = pathlib.Path(c.HOME)
    if evidence_dir is not None:
        try:
            seat_dir = analyst_evidence_path(worktree, evidence_dir, project=project)
        except (OSError, ValueError):
            raise Refused('plan_path_refused') from None
        dir_parts = ('evidence', project, *evidence_dir.split('/'))
    else:
        seat_dir = home_root / 'evidence' / project / 'analysts' / task_slug
        dir_parts = ('evidence', project, 'analysts', task_slug)

    raw = pathlib.Path(file_path)
    if '..' in raw.parts:
        raise Refused('plan_path_refused')
    if not raw.is_absolute():
        raw = seat_dir / raw
    try:
        rel = raw.relative_to(seat_dir)
    except ValueError:
        raise Refused('plan_path_refused') from None
    if not rel.parts or any(part in ('', '.', '..') for part in rel.parts):
        raise Refused('plan_path_refused')

    # Walk every component from HOME with O_NOFOLLOW so no root or intermediate symlink is followed.
    try:
        dir_fd = os.open(home_root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        raise Refused('plan_path_refused') from None
    try:
        for part in (*dir_parts, *rel.parts[:-1]):
            next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = next_fd
        file_fd = os.open(
            rel.parts[-1],
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            dir_fd=dir_fd,
        )
    except OSError:
        raise Refused('plan_path_refused') from None
    finally:
        os.close(dir_fd)

    try:
        info = os.fstat(file_fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size <= 0 or info.st_size > max_bytes:
            raise Refused('plan_path_refused')
    except OSError:
        os.close(file_fd)
        raise Refused('plan_path_refused') from None
    except Refused:
        os.close(file_fd)
        raise
    return seat_dir / rel, file_fd


def validate_plan_review_path(worktree, plan_path, *, evidence_dir=None, repo=None, task=None,
                              max_bytes=PLAN_REVIEW_MAX_BYTES):
    """Validate that a plan-review file is an existing non-symlink bounded regular file in the Analyst's exact evidence dir."""
    target, fd = _open_no_follow_evidence_file(
        worktree, plan_path, evidence_dir=evidence_dir, repo=repo, task=task, max_bytes=max_bytes,
    )
    os.close(fd)
    return target


def _read_bounded_evidence_file(worktree, file_path, *, evidence_dir=None, repo=None, task=None,
                                max_bytes=BRIEF_FILE_MAX_BYTES):
    """Read a bounded UTF-8 file inside the Analyst's exact evidence directory with O_NOFOLLOW."""
    target, fd = _open_no_follow_evidence_file(
        worktree, file_path, evidence_dir=evidence_dir, repo=repo, task=task, max_bytes=max_bytes,
    )
    with os.fdopen(fd, 'rb') as stream:
        raw = stream.read(max_bytes + 1)
    if len(raw) > max_bytes or b'\0' in raw:
        raise Refused('plan_path_refused')
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        raise Refused('plan_path_refused') from None


def _read_plan_receipt(worktree, file_path, *, evidence_dir=None, repo=None, task=None,
                       max_bytes=PLAN_REVIEW_MAX_BYTES):
    """Open and hash a bounded UTF-8 plan file once via O_NOFOLLOW to bind reviewed bytes against TOCTOU."""
    target, fd = _open_no_follow_evidence_file(
        worktree, file_path, evidence_dir=evidence_dir, repo=repo, task=task, max_bytes=max_bytes,
    )
    with os.fdopen(fd, 'rb') as stream:
        raw = stream.read(max_bytes + 1)
    if not raw or len(raw) > max_bytes or b'\0' in raw:
        raise Refused('plan_path_refused')
    try:
        raw.decode('utf-8')
    except UnicodeDecodeError:
        raise Refused('plan_path_refused') from None
    return target, hashlib.sha256(raw).hexdigest(), len(raw)


def _wire_matches_route(wire, canonical_route):
    """Check that Pod's wire payload matches a canonical agent/model/effort route, including AGY model-effort form."""
    if not isinstance(wire, dict) or not isinstance(canonical_route, str):
        return False
    parts = canonical_route.split('/')
    if len(parts) != 3:
        return False
    c_agent, c_model, c_effort = parts
    w_agent = wire.get('agent')
    w_model = wire.get('model')
    w_effort = wire.get('effort')
    if w_agent != c_agent or not isinstance(w_model, str) or not w_model:
        return False
    if w_model == c_model and w_effort == c_effort:
        return True
    return c_agent == 'antigravity' and w_effort in (None, '') and w_model == f'{c_model}-{c_effort}'


def _challenger_session_state(author_handle, dispatched, *, native=None):
    """Prove the Challenger runs in a distinct fresh session; fail closed when unknown or matching."""
    if not isinstance(author_handle, str) or not HANDLE.fullmatch(author_handle):
        return 'unverified', None
    challenger_handle = None
    for key in ('terminal_handle', 'terminal'):
        candidate = dispatched.get(key)
        if isinstance(candidate, str) and HANDLE.fullmatch(candidate):
            challenger_handle = candidate
            break
    if challenger_handle is None:
        dispatch_id = dispatched.get('dispatch')
        if isinstance(dispatch_id, str) and dispatch_id:
            try:
                shown = _local_call(native, 'orchestration', 'worker-show', '--dispatch', dispatch_id, '--full')
            except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
                shown = None
            if isinstance(shown, dict):
                challenger_handle = _worker_terminal_handle(shown)
                if challenger_handle is None:
                    term = shown.get('terminal')
                    candidate = term.get('handle') if isinstance(term, dict) else None
                    if isinstance(candidate, str) and HANDLE.fullmatch(candidate):
                        challenger_handle = candidate
    if challenger_handle is None:
        return 'unverified', None
    if challenger_handle == author_handle:
        return 'reused', challenger_handle
    return 'fresh', challenger_handle


def _observed_effective_route(worktree, dispatched, *, objective=None, pod_runner=_run_pod, native=None):
    """Read the observed EFFECTIVE typed Pod/Orca route for an exact assignment (never requested route or preview)."""
    import om_pod_reads

    assignment_id = dispatched.get('assignment')
    dispatch_id = dispatched.get('dispatch')

    # 1. Preferred: Pod `status --json` typed `assignment_records[].effective_route` for this exact assignment.
    if isinstance(assignment_id, str) and assignment_id:
        cmd = ['status', '--json']
        if objective:
            cmd = ['status', '--objective', str(objective), '--json']
        try:
            st = pod_runner(cmd, cwd=worktree)
            ok, eff = om_pod_reads.assignment_effective_route(st, assignment_id)
            if ok and isinstance(eff, dict):
                effort = eff.get('effort')
                return f"{eff['agent']}/{eff['model']}/{effort}" if effort else f"{eff['agent']}/{eff['model']}"
        except (OSError, ValueError, Refused, subprocess.TimeoutExpired):
            pass

    # 2. Fallback: Orca `worker-show --dispatch <id> --full` `worker.startOptions.launch.effective`.
    if isinstance(dispatch_id, str) and dispatch_id:
        try:
            shown = _local_call(native, 'orchestration', 'worker-show', '--dispatch', dispatch_id, '--full')
            worker = shown.get('worker') if isinstance(shown, dict) else None
            opts = worker.get('startOptions') if isinstance(worker, dict) else None
            launch_meta = opts.get('launch') if isinstance(opts, dict) else None
            eff = launch_meta.get('effective') if isinstance(launch_meta, dict) else None
            if isinstance(eff, dict):
                agent = eff.get('agent')
                model = eff.get('model')
                effort = eff.get('effort')
                if isinstance(agent, str) and agent and isinstance(model, str) and model:
                    return f'{agent}/{model}/{effort}' if isinstance(effort, str) and effort else f'{agent}/{model}'
        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
            pass

    return None


def dispatch_plan_review(worktree, plan_path, title, *, brief='', brief_file=None, author_agent=None,
                         objective=None, dry_run=False, evidence_dir=None, repo=None, task=None,
                         pod_runner=_run_pod, native=None, pod_state_home=None):
    """Dispatch a read-only collect-mode Challenger plan review inside the Analyst folder workspace.

    Enforces:
    - Exact shared-ROOT Analysts folder workspace (`cwd == ROOT`), refusing repo Git worktrees,
      subpath/cd workarounds, and invalid roots before side effects.
    - Pod's read-only `capabilities.folder_no_delivery=true` gate (`pod_folder_support_missing` if absent).
    - Safe bounded O_NOFOLLOW descriptor reads for BOTH plan and brief from `~/evidence/<repo>/analysts/<task-slug>/`
      with SHA-256 plan byte binding against TOCTOU and zero raw plan / secret pasting into Pod logs.
    - Profile chain order on BOTH dry-run AND actual launch (no family exclusion),
      always in a fresh session (never reusing the author's session), never overriding
      an incompatible owner Pin, and never passing `--commit` or `--worktree new-child`.
    - Post-dispatch verification of the observed EFFECTIVE typed Pod/Orca route and fresh session.
    """
    from om_redact import credential_literals

    del author_agent  # Accepted for CLI/caller compatibility; challenger follows profile chain order.

    if brief and brief_file is not None:
        raise ValueError('Provide at most one of --brief or --brief-file.')
    clean_title = ' '.join(str(title or '').split())
    if not clean_title or clean_title.startswith('-') or len(clean_title) > 100 or not clean_title.isprintable():
        raise ValueError('Invalid Challenger plan-review title.')

    binding, run_binding, fp, record, objective_row, _ = _verified_analyst_seat(
        worktree, native, pod_runner=pod_runner, objective=objective, pod_state_home=pod_state_home,
        repo=repo, task=task, evidence_dir=evidence_dir,
        objective_refusal_code='challenger_dispatch_failed',
    )
    effective_repo = fp['project']
    effective_task = fp['task']
    effective_ev_dir = record['evidence_dir']
    effective_objective = objective_row.objective
    workspace_selector = fp['workspace_selector']

    target, plan_sha256, plan_bytes = _read_plan_receipt(
        worktree, plan_path, evidence_dir=effective_ev_dir, repo=effective_repo, task=effective_task,
    )

    if brief_file is not None:
        brief_text = _read_bounded_evidence_file(
            worktree, brief_file, evidence_dir=effective_ev_dir,
            repo=effective_repo, task=effective_task, max_bytes=BRIEF_FILE_MAX_BYTES,
        )
    else:
        brief_text = brief

    if not isinstance(brief_text, str) or '\0' in brief_text or len(brief_text.encode('utf-8')) > BRIEF_FILE_MAX_BYTES:
        raise ValueError('Invalid Challenger plan-review brief.')
    if credential_literals(brief_text):
        raise Refused('plan_path_refused', detail='Challenger brief contains credential literals and was refused.')

    base_cmd = ['dispatch', '--profile', CHALLENGER_PROFILE, '--role', 'investigate',
                '--tab-role', 'Challenger',
                '--objective', effective_objective, '--worktree', workspace_selector]

    profile_seed = pathlib.Path(__file__).resolve().parents[1] / 'templates' / 'pod-profiles.json'
    try:
        _, *allowed_routes = json.loads(profile_seed.read_text(encoding='utf-8'))['profiles'][CHALLENGER_PROFILE].split()
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise Refused('challenger_route_refused', detail='The installed Challenger profile seed is invalid.') from None

    # Preflight before spawning so an incompatible Pin or session-reuse preview is refused.
    try:
        preview = pod_runner([*base_cmd, '--dry-run', '--json'], cwd=worktree)
    except Refused as exc:
        raise Refused('challenger_route_refused', detail=exc.detail) from None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise Refused('challenger_route_refused') from None

    preview_route = str(preview.get('route') or '')
    wire = preview.get('wire') if isinstance(preview.get('wire'), dict) else None
    reuses_session = (
        bool(preview.get('follow_up'))
        or preview.get('reuse_session') is True
        or preview.get('terminal') == binding['handle']
        or preview.get('terminal_handle') == binding['handle']
    )
    if (preview.get('ok') is not True
            or preview.get('role') != 'investigate'
            or preview.get('profile') != CHALLENGER_PROFILE
            or preview.get('mcp') is not False
            or preview_route not in allowed_routes
            or (wire is not None and not _wire_matches_route(wire, preview_route))
            or reuses_session):
        refused_info = preview.get('refused') if isinstance(preview.get('refused'), dict) else {}
        detail = ('Challenger plan review must run in a fresh session, never reusing the author session.'
                  if reuses_session else (refused_info.get('message') or refused_info.get('code')))
        raise Refused('challenger_route_refused', detail=detail)

    if dry_run:
        return {
            'ok': True,
            'dry_run': True,
            'role': 'challenger',
            'profile': CHALLENGER_PROFILE,
            'plan_path': str(target),
            'plan_sha256': plan_sha256,
            'plan_bytes': plan_bytes,
            'route': preview_route,
        }

    # Revalidate the exact live folder Analyst seat, Run/generation, bound objective, evidence context,
    # and actual persisted no-delivery proof AFTER dry-run and immediately BEFORE real dispatch.
    cur_binding, cur_run_binding, cur_fp, cur_record, cur_objective_row, _ = _verified_analyst_seat(
        worktree, native, pod_runner=pod_runner,
        objective=effective_objective,
        pod_state_home=pod_state_home,
        repo=effective_repo,
        task=effective_task,
        evidence_dir=effective_ev_dir,
        objective_refusal_code='challenger_dispatch_failed',
    )
    if cur_binding != binding:
        raise Refused('analyst_terminal_unknown')
    if (cur_fp['analysts_project_id'] != fp['analysts_project_id']
            or cur_fp['workspace_id'] != fp['workspace_id']
            or cur_fp['workspace_instance_id'] != fp['workspace_instance_id']
            or cur_fp['workspace_selector'] != fp['workspace_selector']
            or cur_fp['lab_workspace_id'] != fp['lab_workspace_id']
            or cur_fp['lab_instance_id'] != fp['lab_instance_id']
            or cur_fp['project'] != effective_repo
            or cur_fp['task'] != effective_task
            or cur_fp['topic'] != fp['topic']
            or cur_fp['placement'] != fp['placement']):
        raise Refused('analyst_workspace_invalid')
    if cur_run_binding != run_binding:
        raise Refused('analyst_run_foreign')
    if (cur_objective_row.objective != effective_objective
            or cur_objective_row.repository != objective_row.repository
            or cur_objective_row.run != run_binding[0]
            or cur_objective_row.worktree != str(worktree)
            or cur_record.get('objective') != effective_objective):
        raise Refused('analyst_pod_open_failed')
    if cur_record.get('evidence_dir') != effective_ev_dir:
        raise Refused('plan_path_refused')
    cur_target, cur_plan_sha256, cur_plan_bytes = _read_plan_receipt(
        worktree, plan_path, evidence_dir=effective_ev_dir, repo=effective_repo, task=effective_task,
    )
    if (cur_target, cur_plan_sha256, cur_plan_bytes) != (target, plan_sha256, plan_bytes):
        raise Refused('plan_path_refused', detail='Plan file changed or drifted during Challenger dry-run.')
    if brief_file is not None:
        cur_brief_text = _read_bounded_evidence_file(
            worktree, brief_file, evidence_dir=effective_ev_dir,
            repo=effective_repo, task=effective_task, max_bytes=BRIEF_FILE_MAX_BYTES,
        )
        if cur_brief_text != brief_text:
            raise Refused('plan_path_refused', detail='Brief file changed or drifted during Challenger dry-run.')

    spec_lines = [
        'Read-only Challenger plan review (collect mode; do not edit any files).',
        f'Plan path: {target}',
        f'Required plan SHA-256: {plan_sha256} ({plan_bytes} bytes)',
        'Before reviewing, verify the file at Plan path matches the exact required SHA-256 (bounded no-follow read); '
        'if the file changed or does not match, refuse and report the mismatch instead of reviewing modified content.',
        'This is an architecture/plan review outside Git commit diff gates — do not emit a pretend commit verdict.',
        'Check what could break, hidden assumptions, overengineering, file:line or issue evidence, and simpler alternatives.',
        'Return all findings in ONE structured report via mail/worker_done and close on report.',
    ]
    if brief_text.strip():
        spec_lines += ['', 'Brief:', brief_text.strip()]
    spec_text = '\n'.join(spec_lines) + '\n'

    cmd = [*base_cmd, '--title', clean_title, '--spec-file', '-', '--json']
    try:
        dispatched = pod_runner(cmd, cwd=worktree, stdin=spec_text)
    except Refused as exc:
        raise Refused('challenger_dispatch_failed', detail=exc.detail) from None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise Refused('challenger_dispatch_failed') from None

    if not dispatched.get('dispatch') or not dispatched.get('assignment'):
        raise Refused('challenger_dispatch_failed')
    end_notice_cmd = f"omctl tasks wake --dispatch {dispatched['dispatch']} --title {shlex.quote(clean_title)} --json"
    try:
        from om_operation_cli import register_dispatch_wake
        wake_reply = register_dispatch_wake(dispatched['dispatch'], title=clean_title, timeout=15)
        end_notice = ({'set': True, 'state': wake_reply.get('state'), 'wake': wake_reply.get('wake')}
                      if isinstance(wake_reply, dict) and wake_reply.get('ok') else
                      {'set': False, 'message': 'No end notice was set for this helper.', 'command': end_notice_cmd})
    except Exception:
        end_notice = {'set': False, 'message': 'No end notice was set for this helper.', 'command': end_notice_cmd}

    requested_route = str(dispatched.get('route') or '')
    effective_route = _observed_effective_route(
        worktree, dispatched, objective=effective_objective, pod_runner=pod_runner, native=native,
    )
    session_state, challenger_handle = _challenger_session_state(
        binding['handle'], dispatched, native=native,
    )
    route_drifted = (
        (bool(requested_route) and requested_route not in allowed_routes)
        or (effective_route is not None and effective_route not in allowed_routes)
    )
    if effective_route is None or session_state != 'fresh' or route_drifted:
        # Honest identified partial result: never launch a second Challenger and never accept reused, unproved, or drifted runs.
        if session_state == 'reused':
            reason = 'challenger_reused_author_session'
        elif session_state == 'unverified':
            reason = 'challenger_session_unverified'
        elif effective_route is None:
            reason = 'challenger_effective_route_unverified'
        else:
            reason = 'challenger_effective_route_refused'
        return {
            'ok': False,
            'partial': True,
            'role': 'challenger',
            'profile': CHALLENGER_PROFILE,
            'plan_path': str(target),
            'plan_sha256': plan_sha256,
            'plan_bytes': plan_bytes,
            'assignment': dispatched.get('assignment'),
            'task': dispatched.get('task'),
            'dispatch': dispatched.get('dispatch'),
            'terminal_handle': challenger_handle,
            'requested_route': requested_route or None,
            'effective_route': effective_route,
            'end_notice': end_notice,
            'reason': reason,
        }

    return {
        'ok': True,
        'role': 'challenger',
        'profile': CHALLENGER_PROFILE,
        'plan_path': str(target),
        'plan_sha256': plan_sha256,
        'plan_bytes': plan_bytes,
        'assignment': dispatched.get('assignment'),
        'task': dispatched.get('task'),
        'dispatch': dispatched.get('dispatch'),
        'terminal_handle': challenger_handle,
        'requested_route': requested_route or None,
        'effective_route': effective_route,
        'end_notice': end_notice,
        'route': effective_route,
    }


def _normalize_coordinator_worktree(raw):
    """Validate an explicit --worktree PATH (or path:PATH) for a fresh direct Coordinator launch."""
    if not isinstance(raw, str) or not raw or '\0' in raw or raw != raw.strip():
        return None
    text = raw[5:] if raw.startswith('path:') else raw
    if not text or not os.path.isabs(text) or os.path.normpath(text) != text:
        return None
    path = pathlib.Path(text)
    if path.is_symlink():
        return None
    return path


def _analyst_agy_settings(worktree):
    root, _, _ = _require_analyst_folder(worktree)
    if root.resolve(strict=True) != root:
        raise Refused('analyst_root_invalid')
    return ['--settings', json.dumps({'trustedWorkspaces': [str(root)]})]


def _coordinator_agy_settings_json(worktree=None):
    """Build session-only agy --settings JSON denying MCP/URL tools, disabling the feedback survey, and pre-trusting only this task worktree."""
    import om_core as c

    perms = {}
    settings_path = c.HOME / '.gemini' / 'antigravity-cli' / 'settings.json'
    try:
        fd = os.open(settings_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if stat.S_ISREG(info.st_mode) and info.st_size <= 256 * 1024:
                loaded = json.loads(stream.read(256 * 1024 + 1).decode('utf-8'))
                existing = loaded.get('permissions') if isinstance(loaded, dict) else None
                if isinstance(existing, dict):
                    for key in ('allow', 'ask', 'deny'):
                        vals = existing.get(key)
                        if isinstance(vals, list) and all(isinstance(v, str) and v for v in vals):
                            perms[key] = list(vals)
    except (OSError, ValueError, UnicodeDecodeError):
        pass
    deny = list(perms.get('deny') or ())
    for rule in COORDINATOR_AGY_DENY_RULES:
        if rule not in deny:
            deny.append(rule)
    perms['deny'] = deny
    payload = {'permissions': perms, 'showFeedbackSurvey': False}
    if worktree is not None:
        wt_str = str(pathlib.Path(worktree))
        direct_worktree(wt_str)
        payload['trustedWorkspaces'] = [wt_str]
    return json.dumps(payload, sort_keys=True, separators=(',', ':'))


def _coordinator_agy_agent_markdown(agent_name):
    """Render seat-scoped Antigravity coordinator agent frontmatter with inheritMcp:false and strict allowlist."""
    tools_yaml = '\n'.join(f'  - {tool}' for tool in COORDINATOR_AGY_ALLOWED_TOOLS)
    return (
        '---\n'
        f'name: {agent_name}\n'
        'description: OS coordinator seat with MCP and browser tools disabled\n'
        'mainAgent: true\n'
        'subagent: false\n'
        'inheritMcp: false\n'
        'inheritCustomizations: true\n'
        'tools:\n'
        f'{tools_yaml}\n'
        '---\n\n'
        'OS coordinator seat. MCP and browser tools are disabled for this seat.\n'
    )


def _safe_copy_regular_file(src, dst, *, owner_uid, max_bytes=COORDINATOR_AGY_MIRROR_MAX_BYTES):
    """Copy a bounded regular non-symlink file owned by root or owner_uid into a private 0600 destination."""
    try:
        fd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return False
    except OSError:
        return False
    try:
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode)
                    or info.st_uid not in (0, owner_uid)
                    or info.st_size > max_bytes):
                return False
            data = stream.read(max_bytes + 1)
        if len(data) > max_bytes:
            return False
        dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        out_fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        with os.fdopen(out_fd, 'wb') as out:
            out.write(data)
            out.flush()
        return True
    except OSError:
        return False


def _scan_workspace_agy_configs(worktree, agent_name):
    """Refuse workspace plugin lists, symlinks and colliding agent definitions. Regular MCP files are fine: the seat agent never loads them."""
    import om_core as c

    root = pathlib.Path(worktree)
    wt_boundary = c.HOME / 'worktrees'
    cur = root
    for _ in range(8):
        for dirname in COORDINATOR_AGY_CUSTOMIZATION_DIRS:
            cdir = cur / dirname
            try:
                cinfo = os.lstat(cdir)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise Refused(
                    'coordinator_mcp_scope_unenforceable',
                    detail=f'Could not inspect workspace customization dir {dirname}: {type(exc).__name__}',
                ) from None
            if stat.S_ISLNK(cinfo.st_mode) or not stat.S_ISDIR(cinfo.st_mode):
                raise Refused(
                    'coordinator_mcp_scope_unenforceable',
                    detail=f'Workspace {dirname} must be a real directory, not a symlink.',
                )
            agents_subdir = cdir / 'agents'
            if os.path.lexists(agents_subdir):
                ainfo = os.lstat(agents_subdir)
                if stat.S_ISLNK(ainfo.st_mode) or not stat.S_ISDIR(ainfo.st_mode):
                    raise Refused(
                        'coordinator_mcp_scope_unenforceable',
                        detail=f'Workspace {dirname}/agents must be a real directory.',
                    )
            for candidate in (agents_subdir / f'{agent_name}.md', agents_subdir / agent_name / 'agent.md'):
                if os.path.lexists(candidate):
                    raise Refused(
                        'coordinator_mcp_scope_unenforceable',
                        detail=f'Workspace defines conflicting agent {agent_name}.',
                    )
            plugins_manifest = cdir / 'plugins.json'
            if os.path.lexists(plugins_manifest):
                raise Refused(
                    'coordinator_mcp_scope_unenforceable',
                    detail=f'Workspace {dirname}/plugins.json is not allowed for isolated Antigravity coordinators.',
                )
            mcp_path = cdir / 'mcp_config.json'
            if os.path.lexists(mcp_path):
                minfo = os.lstat(mcp_path)
                if stat.S_ISLNK(minfo.st_mode) or not stat.S_ISREG(minfo.st_mode):
                    raise Refused(
                        'coordinator_mcp_scope_unenforceable',
                        detail=f'Workspace {dirname}/mcp_config.json must be a regular file.',
                    )
            pdir = cdir / 'plugins'
            if os.path.lexists(pdir):
                pinfo = os.lstat(pdir)
                if stat.S_ISLNK(pinfo.st_mode) or not stat.S_ISDIR(pinfo.st_mode):
                    raise Refused(
                        'coordinator_mcp_scope_unenforceable',
                        detail=f'Workspace {dirname}/plugins must be a real directory.',
                    )
                for entry in sorted(os.listdir(pdir)):
                    entry_path = pdir / entry
                    einfo = os.lstat(entry_path)
                    if stat.S_ISLNK(einfo.st_mode):
                        raise Refused(
                            'coordinator_mcp_scope_unenforceable',
                            detail=f'Workspace plugin {dirname}/plugins/{entry} must not be a symlink.',
                        )
                    if not stat.S_ISDIR(einfo.st_mode):
                        continue
                    sub_mcp = entry_path / 'mcp_config.json'
                    if os.path.lexists(sub_mcp):
                        sinfo = os.lstat(sub_mcp)
                        if stat.S_ISLNK(sinfo.st_mode) or not stat.S_ISREG(sinfo.st_mode):
                            raise Refused(
                                'coordinator_mcp_scope_unenforceable',
                                detail=f'Workspace plugin {entry}/mcp_config.json must be a regular file.',
                            )
        if os.path.lexists(cur / '.git') or cur == cur.parent or cur == wt_boundary:
            break
        cur = cur.parent


def _ensure_owner_dir(path, *, owner_uid):
    """Ensure a real non-symlink owner-owned directory exists (creating mode 0700 if absent)."""
    target = pathlib.Path(path)
    if not os.path.lexists(target):
        target.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = os.lstat(target)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or info.st_uid != owner_uid:
        raise Refused(
            'coordinator_mcp_scope_unenforceable',
            detail=f'Antigravity folder is unsafe: {target.name}',
        )
    return target


def _agy_seat_name(agent_name):
    return 'agy-coord-' + agent_name.removeprefix(COORDINATOR_AGY_AGENT_PREFIX)


def _agy_seat_dir(worktree, agent_name):
    from om_roles_thin import status_path

    project, task = direct_worktree(worktree)
    return status_path(project, '0' * 32, task).parent / _agy_seat_name(agent_name)


def _stage_coordinator_agy_config(worktree, *, nonce=None):
    """Stage the seat's own Antigravity folder: config/ with no MCP servers and the restricted agent, and a link to the
    existing antigravity-cli folder. The sign-in is used through that link and never copied."""
    import om_core as c
    from om_roles_thin import status_directory

    try:
        direct_worktree(worktree)
    except (ValueError, KeyError, TypeError):
        raise Refused(
            'coordinator_mcp_scope_unenforceable',
            detail='Antigravity coordinator isolation requires a registered task worktree.',
        ) from None
    token = nonce if isinstance(nonce, str) and re.fullmatch(r'[0-9a-f]{16}', nonce) else secrets.token_hex(8)
    agent_name = COORDINATOR_AGY_AGENT_PREFIX + token
    _scan_workspace_agy_configs(worktree, agent_name)
    owner_uid = c.uidgid()[0]
    seat_dir = _agy_seat_dir(worktree, agent_name)
    config_dir = seat_dir / 'config'
    try:
        dir_fd = status_directory(seat_dir.parent, create=True)
        os.close(dir_fd)
        seat_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(seat_dir, 0o700)
        config_dir.mkdir(mode=0o700, exist_ok=True)
        os.chmod(config_dir, 0o700)
        agents_dir = config_dir / 'agents'
        agents_dir.mkdir(mode=0o700, exist_ok=True)
        os.chmod(agents_dir, 0o700)
        for rel_path, content in (
            (config_dir / 'mcp_config.json', '{"mcpServers":{}}\n'),
            (config_dir / 'config.json', '{"plugins":{"swarm":{"enabled":false}}}\n'),
            (agents_dir / f'{agent_name}.md', _coordinator_agy_agent_markdown(agent_name)),
        ):
            fd = os.open(rel_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as out:
                out.write(content)
                out.flush()
        data_dir = _ensure_owner_dir(c.HOME / '.gemini' / 'antigravity-cli', owner_uid=owner_uid)
        (seat_dir / data_dir.name).symlink_to(data_dir)
        global_cfg = _ensure_owner_dir(c.HOME / '.gemini' / 'config', owner_uid=owner_uid)
        _safe_copy_regular_file(global_cfg / 'hooks.json', config_dir / 'hooks.json', owner_uid=owner_uid)
        import om_install
        agy_plugin_name = pathlib.Path(om_install.AGY_PLUGIN_DIR).name
        om_plugin_src = global_cfg / 'plugins' / agy_plugin_name
        om_plugin_dst = config_dir / 'plugins' / agy_plugin_name
        if _safe_copy_regular_file(om_plugin_src / 'plugin.json', om_plugin_dst / 'plugin.json', owner_uid=owner_uid):
            _safe_copy_regular_file(
                om_plugin_src / 'rules' / 'AGENTS.md',
                om_plugin_dst / 'rules' / 'AGENTS.md',
                owner_uid=owner_uid,
            )
    except Refused:
        _cleanup_agy_seat_dir(seat_dir)
        raise
    except (OSError, ValueError) as exc:
        _cleanup_agy_seat_dir(seat_dir)
        raise Refused(
            'coordinator_mcp_scope_unenforceable',
            detail=f'Failed to stage private Antigravity coordinator config: {type(exc).__name__}',
        ) from None
    return {
        'agent_name': agent_name,
        'gemini_dir': seat_dir,
        'settings_json': _coordinator_agy_settings_json(worktree),
    }


def _prove_isolated_agy_launch(executable, seat, worktree, *, env,
                               timeout=COORDINATOR_AGY_PROBE_TIMEOUT):
    """Prove with the seat's own folder that zero MCP servers exist and the restricted seat agent is discovered."""
    import om_core as c

    folder = ['--gemini_dir', str(seat['gemini_dir'])]
    agent_name = seat['agent_name']
    try:
        mcp_proc = subprocess.run(
            [executable, *folder, 'mcp', 'list'],
            cwd=str(worktree), env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError) as exc:
        if isinstance(exc, subprocess.TimeoutExpired):
            c.note_unanswered('agy check')
        raise Refused(
            'coordinator_mcp_scope_unenforceable',
            detail=f'agy mcp list probe failed: {type(exc).__name__}',
        ) from None
    if mcp_proc.returncode != 0 and 'not defined: -gemini_dir' in (mcp_proc.stderr or '') + (mcp_proc.stdout or ''):
        raise Refused(
            'coordinator_mcp_scope_unenforceable',
            detail='This agy version no longer knows --gemini_dir, which gives the seat its own settings folder.',
        )
    mcp_lines = [line.strip() for line in (mcp_proc.stdout or '').splitlines() if line.strip()]
    if (mcp_proc.returncode != 0
            or len(mcp_lines) != 1
            or mcp_lines[0].lower().rstrip('.') != 'no mcp servers configured'):
        raise Refused(
            'coordinator_mcp_scope_unenforceable',
            detail=f'agy mcp list did not prove zero MCP servers (rc={mcp_proc.returncode}, lines={len(mcp_lines)}).',
        )
    try:
        agent_proc = subprocess.run(
            [executable, *folder, '--settings', seat['settings_json'], '--agent', agent_name, 'agent'],
            cwd=str(worktree), env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError) as exc:
        if isinstance(exc, subprocess.TimeoutExpired):
            c.note_unanswered('agy check')
        raise Refused(
            'coordinator_mcp_scope_unenforceable',
            detail=f'agy agent probe failed: {type(exc).__name__}',
        ) from None
    agent_lines = [line.strip() for line in (agent_proc.stdout or '').splitlines() if line.strip()]
    if agent_proc.returncode != 0 or agent_name not in agent_lines:
        raise Refused(
            'coordinator_mcp_scope_unenforceable',
            detail=f'agy did not discover isolated seat agent {agent_name} with session settings (rc={agent_proc.returncode}).',
        )


def _cleanup_agy_seat_dir(seat_dir):
    """Best-effort scoped removal of one agy-coord-<token> folder; its antigravity-cli link is removed, never followed."""
    import shutil
    target = pathlib.Path(seat_dir)
    if not re.fullmatch(r'agy-coord-[0-9a-f]{16}\Z', target.name):
        return
    with contextlib.suppress(OSError):
        info = os.lstat(target)
        if not stat.S_ISLNK(info.st_mode) and stat.S_ISDIR(info.st_mode):
            shutil.rmtree(target)


def _preflight_coordinator_agy(worktree, executable, *, env=None):
    """Verify Antigravity isolation with a disposable seat folder."""
    from om_toolchain import AGY_NO_UPDATE

    seat = _stage_coordinator_agy_config(worktree)
    probe_env = dict(os.environ if env is None else env)
    probe_env.update(role_browser_env('coordinator'))
    k, v = AGY_NO_UPDATE.split('=', 1)
    probe_env[k] = v
    try:
        _prove_isolated_agy_launch(str(executable), seat, worktree, env=probe_env)
    finally:
        _cleanup_agy_seat_dir(seat['gemini_dir'])


@contextlib.contextmanager
def _coordinator_worktree_lock(worktree):
    """Non-blocking per-worktree lock preventing concurrent overlapping coordinator launches/resumes."""
    import om_roles_thin as roles_thin

    project, task = direct_worktree(worktree)
    lock_dir = roles_thin.CLAUDE_STATUS_DIR / '.coordinator-locks'
    lock_name = hashlib.sha256(f'{project}\0{task}'.encode('utf-8')).hexdigest()[:32] + '.lock'
    dir_fd = roles_thin.status_directory(lock_dir, create=True)
    lock_fd = None
    try:
        lock_fd = os.open(lock_name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dir_fd)
        roles_thin._give_to_owner(lock_fd)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused('coordinator_lock_busy') from None
        yield
    finally:
        if lock_fd is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
        os.close(dir_fd)


def _read_pod_holds(*, pod_config_reader=None, now=None):
    """Read and validate Pod paused/soft-drained holds via `pod config --json`."""
    import om_core as c
    import om_quota_handoff as qh

    if callable(pod_config_reader):
        raw = pod_config_reader()
        if isinstance(raw, dict) and 'paused_agents' in raw and 'soft_drained_agents' in raw and 'ok' in raw:
            return raw
        return qh.parse_pod_config_holds(raw, now=now)
    try:
        raw = _run_pod(['config', '--json'], cwd=str(c.HOME), timeout=10.0)
    except (OSError, ValueError, Refused, subprocess.TimeoutExpired):
        return qh.parse_pod_config_holds(None, now=now)
    return qh.parse_pod_config_holds(raw, now=now)


def _merge_coordinator_quota_refresh(cached, live):
    """Keep live quota evidence while filling unreadable fallback pools from cache."""
    import om_orca_quota as oq

    codex = live['pools']['codex']
    failure = None
    if not codex['available']:
        failure = codex['code'] or live['code'] or 'window_unreadable'
    if not live['ok']:
        return dict(cached, codex_refresh_failure=failure)

    providers = dict(live['providers'])
    pools = dict(live['pools'])
    for name in ('claude-max', *oq.AGY_POOLS):
        pool = pools[name]
        provider = pool['provider']
        session = pool['session']
        if (providers[provider]['status'] == 'rate_limited' or pool['available']
                or (not pool['stale'] and session and not session['expired'])):
            continue
        pools[name] = cached['pools'][name]
        if not providers[provider]['available']:
            providers[provider] = cached['providers'][provider]
    return dict(live, providers=providers, pools=pools, codex_refresh_failure=failure)


def _read_coordinator_quota(*, quota_reader=None, now=None, timeout=COORDINATOR_QUOTA_TIMEOUT,
                            refresh_expired_codex=False):
    """Read shared quota, with an optional one-shot refresh for route selection."""
    import om_orca_quota as oq

    if callable(quota_reader):
        return quota_reader()
    cached = oq.read_cached_quota(now=now)
    cached_ok = isinstance(cached, dict) and cached.get('ok') is True
    cached_weekly = cached['pools']['codex'].get('weekly') if cached_ok else None
    refresh_expired = refresh_expired_codex and cached_weekly and cached_weekly['expired']
    if cached_ok and cached.get('stale') is not True and not refresh_expired:
        return cached
    try:
        if os.geteuid() != 0:
            deadline = time.monotonic() + float(timeout)

            def _rem():
                return max(oq.AGY_TIMEOUT_MIN_S, min(oq.AGY_TIMEOUT_MAX_S, deadline - time.monotonic()))

            live = oq.fetch_rate_limits(
                now=now,
                timeout=timeout,
                runner=lambda: oq.local_orca_account_list(timeout=_rem()),
                agy_runner=lambda: oq.local_agy_usage(timeout=_rem()),
                state_dir=oq.STATE_DIR,
            )
        else:
            live = oq.fetch_rate_limits(now=now, timeout=timeout, state_dir=oq.STATE_DIR)
    except Exception:
        if not refresh_expired:
            return cached
        return dict(cached, codex_refresh_failure='read_failed')

    if refresh_expired:
        return _merge_coordinator_quota_refresh(cached, live)
    if refresh_expired_codex and live['pools']['codex']['code'] == 'window_expired':
        return dict(live, codex_refresh_failure='window_expired')
    return live


def _local_claude_usage_runner(argv, timeout):
    """Run om_claude_usage's bounded reader directly at the current non-root UID with sanitized Orca env."""
    from om_orca_names import local_orca_env

    proc = subprocess.run(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=local_orca_env(),
        timeout=timeout,
    )
    return proc.returncode, proc.stdout[:4097], b''


def _read_coordinator_claude_usage(*, claude_reader=None, timeout=COORDINATOR_QUOTA_TIMEOUT):
    """Read local Claude subscription weekly usage without root when Orca's claude-max reading is unavailable."""
    import om_claude_usage as cu

    if callable(claude_reader):
        return claude_reader()
    try:
        if os.geteuid() != 0:
            return cu.read(timeout=timeout, runner=_local_claude_usage_runner)
        return cu.read(timeout=timeout)
    except Exception:
        return None


def _format_selection_skips(skips):
    parts = []
    for item in skips or ():
        r = item.get('route') if isinstance(item, dict) else None
        reasons = item.get('reasons') if isinstance(item, dict) else None
        if isinstance(r, dict):
            label = f"{r.get('agent')}/{r.get('model')}/{r.get('effort')}"
            parts.append(f"{label}: {', '.join(reasons or ('unavailable',))}")
    return '; '.join(parts)


_COMPLEX_TIER_MARKER_RE = re.compile(
    r'^[ \t]*(?:#{1,6}[ \t]+|[-*][ \t]+)?'
    r'(?:\[complex\]|(?:coordinator[ \t]+)?tier[ \t]*:[ \t]*complex\b|'
    r'complex[ \t]*(?=[:–—]|-[ \t]|$))'
    r'|^[ \t]*#{1,6}[ \t]+[^\n]+\(complex[ \t]*(?=[,)])',
    re.I | re.M,
)
_COMPLEX_LABEL_FIX = f'Add the `{COORDINATOR_COMPLEX_LABEL}` label to the issue, or open from the issue with `pod open --issue N`.'


_BRIEF_LABEL = re.compile(
    r'(?<!\w)[*_]{0,2}brief[*_]{0,2}[ \t]*:[*_]{0,2}[ \t]*(?:\r?\n[ \t]*)?(?:see[ \t]+)?'
    r'(?:\[[^\]\n]*\]\()?', re.I,
)
_LOCAL_BRIEF_TARGET = re.compile(r'(?!`*https?://)(?:`*[ \t]*[~/]|\S+\.md\b)', re.I)
_BRIEF_REFERENCE = re.compile(
    r'(?P<quote>`+)?[ \t]*(?P<path>(?:~/|/)[^\s`]+\.md)(?(quote)[ \t]*(?P=quote))'
    r'\)?(?=[.,;]?(?:\s|$))', re.I,
)
_BRIEF_SECTION = re.compile(r'[ \t]+section\b[ \t]*(?P<name>[^\r\n(,;)]*)', re.I)
_BRIEF_HEADING = re.compile(r'^[ ]{0,3}(#{1,6})[ \t]+(.+)$', re.M)


def _brief_prose(brief):
    """Keep fenced examples out of both the heading tree and tier markers."""
    fence = ''
    for line in brief.splitlines():
        if fence:
            closing = line.lstrip(' ')
            if (len(line) - len(closing) <= 3 and closing.startswith(fence)
                    and not closing.lstrip(fence[0]).strip()):
                fence = ''
        elif opening := re.match(r'^ {0,3}(`{3,}(?=[^`]*$)|~{3,})', line):
            fence = opening[1]
        else:
            yield line
    if fence:
        raise Refused('plan_path_refused')


def _coordinator_brief_section(brief, name):
    """Include each ancestor's introduction but exclude sibling jobs."""
    section = re.compile(rf'^{re.escape(name)}(?=\s*[:(·—–]|[ \t]+-|[.](?:\s|$)|\s*$)', re.I)
    headings = list(_BRIEF_HEADING.finditer(brief))
    matches = [i for i, heading in enumerate(headings) if section.match(heading[2])]
    if len(matches) != 1:
        raise Refused('plan_path_refused')
    index = matches[0]
    depth = len(headings[index][1])
    end = next((h.start() for h in headings[index + 1:] if len(h[1]) <= depth), len(brief))
    parts = [brief[headings[index].start():end]]
    for i in range(index - 1, -1, -1):
        if len(headings[i][1]) < depth:
            parts.append(brief[headings[i].start():headings[i + 1].start()])
            depth = len(headings[i][1])
    return '\n'.join(reversed(parts))


def _coordinator_briefs(project, text):
    import om_core as c

    for label in _BRIEF_LABEL.finditer(text):
        if not _LOCAL_BRIEF_TARGET.match(text, label.end()):
            continue
        try:
            ref = _BRIEF_REFERENCE.match(text, label.end())
            if not ref:
                raise Refused('plan_path_refused')
            path = ref['path']
            path = c.HOME / path[2:] if path.startswith('~/') else pathlib.Path(path)
            relative = path.relative_to(c.HOME / 'evidence' / project / 'analysts')
            if len(relative.parts) < 2:
                raise Refused('plan_path_refused')
            brief = _read_bounded_evidence_file(None, str(path), repo=project, task=relative.parts[0])
            brief = '\n'.join(_brief_prose(brief)).replace('**', '').replace('__', '')
            if section := _BRIEF_SECTION.match(text, ref.end()):
                name = section['name'].strip().removesuffix('.')
                if not name:
                    raise Refused('plan_path_refused')
                brief = _coordinator_brief_section(brief, name)
        except (Refused, OSError, ValueError):
            raise Refused(
                'coordinator_complex_label_required',
                detail='Could not verify the referenced coordinator brief. Correct the citation or restore the file.',
            ) from None
        yield brief


def _require_coordinator_complex_label(tier, *texts, project):
    if tier == 'complex':
        return
    for text in (text for text in texts if isinstance(text, str)):
        if (_COMPLEX_TIER_MARKER_RE.search(text.replace('**', '').replace('__', ''))
                or any(_COMPLEX_TIER_MARKER_RE.search(brief) for brief in _coordinator_briefs(project, text))):
            raise Refused('coordinator_complex_label_required', detail=_COMPLEX_LABEL_FIX)


def _coordinator_objective_tier_inputs(worktree, status):
    """Read the bound Pod source and its explicit tier markers."""
    import om_core as c
    import om_pod_reads as pod_reads
    from om_priority import read_issue
    from om_roles_thin import coordinator_issue_tier

    if not isinstance(status.get('source'), str):
        return None, ()
    project, _ = direct_worktree(worktree)
    repository = f'{c.OWNER}/{project}'
    try:
        row = pod_reads.read_objective_log(
            pod_reads.pod_objectives_home(home=c.HOME), pod_reads.key(repository), status['objective'],
        )
        source = row['source']
        if (row['worktree'] != str(worktree) or row['repository'] != repository
                or row['state'] != 'open' or row['run'] != status.get('run') or source is None):
            raise ValueError
    except (OSError, ValueError, KeyError, pod_reads.Problem):
        raise Refused('coordinator_objective_missing', detail='Could not verify the full Pod objective source.') from None
    if source['kind'] == 'text':
        _require_coordinator_complex_label('standard', source['text'], project=project)
        return None, ()
    issue = read_issue(source['repository'], source['number'])
    tier = coordinator_issue_tier(issue)
    if tier is None:
        raise Refused('coordinator_issue_labels_unproved', detail=f"Could not verify labels for issue #{source['number']}.")
    return tier, (issue.get('title'), issue.get('body'))


def _coordinator_worktree_issue(worktree):
    import om_core as c
    from om_orca_names import task_issue_number
    from om_priority import read_issue
    from om_roles_thin import coordinator_issue_tier
    from om_start_ready import StartReadyRefused, _registered_issue_numbers

    try:
        project, task = direct_worktree(worktree)
        if not _is_registered_repo(project):
            raise ValueError
        repo = f'{c.OWNER}/{project}'
        response = _local_call(None, 'worktree', 'show', '--worktree', f'path:{worktree}')
        tree = response.get('worktree')
        if (not isinstance(tree, dict) or tree.get('path') != str(worktree)
                or tree.get('hostId') != 'local' or tree.get('isMainWorktree') is not False):
            raise ValueError
        issues = _registered_issue_numbers(tree, repo)
        number = task_issue_number(task)
        if number is not None:
            if not 1 <= number <= 9_999_999:
                raise ValueError
            issues.add(number)
        if len(issues) > 1:
            raise ValueError
    except (StartReadyRefused, Refused, AttributeError, OSError, ValueError, subprocess.TimeoutExpired):
        raise Refused('coordinator_issue_labels_unproved', detail='Could not prove the worktree issue binding.') from None
    metadata = (tree.get('displayName'), tree.get('comment'))
    if not issues:
        _require_coordinator_complex_label('standard', *metadata, project=project)
        return project, None, 'standard'
    number = next(iter(issues))
    issue = read_issue(repo, number)
    tier = coordinator_issue_tier(issue)
    if tier is None:
        raise Refused('coordinator_issue_labels_unproved', detail=f'Could not verify labels for issue #{number}.')
    _require_coordinator_complex_label(tier, *metadata, issue.get('title'), issue.get('body'), project=project)
    return project, number, tier


def select_coordinator_launch_route(*, refused_agents=(), refusal_kind=None, now=None,
                                    pod_config_reader=None, quota_reader=None, claude_reader=None,
                                    chain=None, tier='standard'):
    """Select the first available step in the reserved tier with diagnosable skips."""
    import om_quota_handoff as qh
    from om_roles_thin import COORDINATOR_ROUTES_BY_TIER

    if chain is None:
        chain = COORDINATOR_ROUTES_BY_TIER[tier]

    now = None if now is None else float(now)
    holds = _read_pod_holds(pod_config_reader=pod_config_reader, now=now)
    quota = _read_coordinator_quota(quota_reader=quota_reader, now=now, refresh_expired_codex=True)
    quota_now = time.time() if now is None else now
    if callable(claude_reader):
        claude_reading = claude_reader()
    elif qh._claude_weekly_from_sources(None, quota, quota_now).get('stage') == 'unknown':
        claude_reading = _read_coordinator_claude_usage()
    else:
        claude_reading = None
    decision_now = time.time() if now is None else now
    decision = qh.select_coordinator_route(
        chain=chain,
        holds=holds,
        quota_snapshot=quota,
        claude_reading=claude_reading,
        refused_agents=refused_agents,
        refusal_kind=refusal_kind,
        now=decision_now,
    )
    refresh_failure = quota.get('codex_refresh_failure') if isinstance(quota, dict) else None
    if refresh_failure:
        for step in (*decision['steps'], *decision['skips']):
            if step['route']['agent'] == 'codex':
                step['reasons'].append(f'codex_quota_refresh_failed:{refresh_failure}')
    if not decision.get('ok'):
        code = str(decision.get('code') or 'coordinator_no_eligible_route')
        detail = _format_selection_skips(decision.get('skips'))
        raise Refused(code, detail=detail or None)
    return decision


def _read_worktree_pod_status(worktree, *, objective=None, timeout=10.0):
    """Run `pod status --local [--objective ID] --json` inside the exact task worktree."""
    args = ['status', '--local']
    if objective is not None:
        args.extend(['--objective', str(objective)])
    args.append('--json')
    return _run_pod(args, cwd=str(worktree), timeout=timeout)


def _terminal_is_idle(handle, *, native=None, term_raw=None, timeout=COORDINATOR_RECEIPT_CALL_TIMEOUT):
    """Non-blocking 1ms idle snapshot for an existing coordinator terminal (never displaces active work)."""
    aw = term_raw.get('agentWait') if isinstance(term_raw, dict) else None
    if isinstance(aw, dict) and str(aw.get('state') or '').lower() in ('running', 'working', 'busy'):
        return False
    try:
        reply = _local_call(
            native, 'terminal', 'wait', '--terminal', handle, '--for', 'tui-idle', '--timeout-ms', '1',
            timeout=timeout,
        )
    except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
        return False
    wait = reply.get('wait') if isinstance(reply, dict) else None
    return isinstance(wait, dict) and wait.get('satisfied') is True and not wait.get('blockedReason')


QUOTA_PANE_QUIET_MS = 10_000


def _quota_dead_banner(term_raw, agent, *, native=None, timeout=COORDINATOR_RECEIPT_CALL_TIMEOUT, now_ms=None,
                       read_screen=True, require_quiet=True):
    """Return the usage-limit banner when it is the pane's latest provider output, else None (#1284).

    Such a pane is refused, not working, even when Orca reports it busy because a wake prompt was typed.
    Orca's preview holds only the last few hundred characters, so a pane quiet for QUOTA_PANE_QUIET_MS
    is also checked on its rendered screen; a pane still printing (a working spinner) is never read.
    A lead route switch passes require_quiet=False: Codex redraws its footer every few seconds, so a dead
    pane is never quiet, and the banner must still be the latest output on the screen it reads (#1286).
    """
    import om_quota_handoff as qh

    if not isinstance(term_raw, dict):
        return None
    banner = qh.latest_quota_banner(term_raw.get('preview'), agent=agent)
    if banner is not None or not read_screen:
        return banner
    last_output = term_raw.get('lastOutputAt')
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    if require_quiet and (type(last_output) is not int or now_ms - last_output < QUOTA_PANE_QUIET_MS):
        return None
    # A typed wake prompt is a composer draft; the banner rule below ignores composer text.
    screen = _read_terminal_screen_text(term_raw.get('handle'), native=native, timeout=timeout, allow_draft=True)
    return qh.latest_quota_banner(screen, agent=agent)


def _parse_terminal_screen_reply(reply, handle, *, allow_draft=False):
    """Validate an Orca `terminal read --screen` reply and return its joined lines, or None."""
    term = reply.get('terminal') if isinstance(reply, dict) else None
    if (not isinstance(term, dict)
            or term.get('handle') != handle
            or term.get('source') != 'screen'
            or term.get('limited') not in (False, None)
            or (term.get('draft') and not allow_draft)
            or not isinstance(term.get('tail'), list)
            or not all(isinstance(row, str) for row in term['tail'])):
        return None
    truncated = term.get('truncated')
    if truncated not in (False, None):
        # Live Codex screens report truncated=True once scrollback exists while still holding the full
        # current bottom frame (matching om_roles_thin.complete_display_screen); require explicit current-bottom proof.
        if not (truncated is True
                and term.get('limited') is False
                and isinstance(term.get('latestCursor'), str) and term['latestCursor']
                and term.get('nextCursor') == term['latestCursor']):
            return None
    return '\n'.join(term['tail'])


def _read_terminal_screen_text(handle, *, native=None, timeout=COORDINATOR_RECEIPT_CALL_TIMEOUT, allow_draft=False):
    """Read an unclipped rendered screen frame via `orca terminal read --screen --limit 2000`, or None."""
    if not isinstance(handle, str) or not HANDLE.fullmatch(handle):
        return None
    try:
        reply = _local_call(
            native, 'terminal', 'read', '--terminal', handle, '--screen', '--limit', '2000',
            timeout=timeout,
        )
    except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
        return None
    return _parse_terminal_screen_reply(reply, handle, allow_draft=allow_draft)


def _content_refusal_unproved_detail(handle, reason):
    """Word coordinator_content_refusal_unproved detail by exact failure reason."""
    code = str(reason or 'rollout_unproved')
    if code == 'screen_unreadable':
        return f'Prior coordinator pane {handle} rendered screen was unreadable or incomplete ({code}).'
    if code == 'footer_session_id_missing':
        return f'Prior coordinator pane {handle} showed a refusal banner, but the screen footer session ID was missing ({code}).'
    return f'Prior coordinator pane {handle} showed a refusal banner, but rollout proof failed ({code}).'


def _recheck_open_objective_at_close(wt, objective_id, *, expected_run, status_reader):
    """Re-read the exact Pod objective immediately before closing a prior coordinator pane."""
    if not callable(status_reader):
        return expected_run
    try:
        fresh = status_reader(wt)
    except (OSError, ValueError, Refused, subprocess.TimeoutExpired):
        raise Refused(
            'coordinator_objective_missing',
            detail='Could not re-verify objective status before closing prior coordinator pane.',
        ) from None
    if (not isinstance(fresh, dict) or fresh.get('state') != 'open'
            or fresh.get('objective') != objective_id):
        raise Refused(
            'coordinator_objective_missing',
            detail='Objective is no longer open before closing prior coordinator pane.',
        )
    fresh_run = (
        fresh.get('run').strip()
        if isinstance(fresh.get('run'), str) and fresh.get('run').strip()
        else None
    )
    if fresh_run != expected_run:
        raise Refused(
            'coordinator_active',
            detail=f'Objective {objective_id} Run changed ({expected_run or "none"} -> {fresh_run or "none"}) before close.',
        )
    return fresh_run


def _verify_content_refusal_close_boundary(wt, handle, *, expected_agent, run_id,
                                           term_raw=None, native=None,
                                           expected_proof=None,
                                           timeout=COORDINATOR_RECEIPT_CALL_TIMEOUT):
    """Under lock, prove Run holder, idle state, provider, live screen, and Codex rollout turn before close."""
    import om_agents
    import om_quota_handoff as qh

    if not isinstance(run_id, str) or not run_id.strip():
        raise Refused(
            'coordinator_active',
            detail=f'Cannot close coordinator pane {handle} for content refusal without a verified Run binding.',
        )
    norm_run = run_id.strip()
    current_holder = _run_coordinator_holder(norm_run, native=native, timeout=timeout)
    if current_holder != handle:
        raise Refused(
            'coordinator_active',
            detail=f'Prior coordinator pane {handle} is no longer the current Run holder for {norm_run}.',
        )
    if term_raw is None:
        try:
            shown = _local_call(native, 'terminal', 'show', '--terminal', handle, timeout=timeout)
            term_raw = shown.get('terminal') if isinstance(shown, dict) else None
            binding = coordinator_terminal_binding(term_raw)
        except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
            raise Refused('coordinator_active', detail=f'Prior coordinator pane {handle} could not be re-verified.') from None
        if (binding['handle'] != handle
                or binding['worktreePath'] != str(wt)
                or term_raw.get('connected') is not True
                or term_raw.get('orphaned') is True):
            raise Refused('coordinator_active', detail=f'Prior coordinator pane {handle} no longer belongs to this worktree.')
        if _read_active_coordinator_handoff(wt, term_raw) is not None or not _terminal_is_idle(handle, native=native, term_raw=term_raw, timeout=timeout):
            raise Refused('coordinator_active', detail=f'Prior coordinator pane {handle} is active or booting.')
    raw_term_agent = term_raw.get('agentIdentity')
    norm_term_agent = (
        om_agents.normalize(raw_term_agent.strip())
        if isinstance(raw_term_agent, str) and raw_term_agent.strip() else None
    )
    if norm_term_agent is not None and om_agents.is_agent(norm_term_agent):
        if norm_term_agent != expected_agent:
            raise Refused(
                'coordinator_refused_provider_mismatch',
                detail=f'Prior coordinator pane {handle} is {norm_term_agent}, contradicting refused provider {expected_agent}.',
            )
    else:
        stored_agent = _stored_coordinator_receipt_agent(wt, handle)
        if stored_agent != expected_agent:
            raise Refused(
                'coordinator_refused_provider_mismatch',
                detail=f'Prior coordinator pane {handle} provider could not be verified as {expected_agent}.',
            )
    screen_text = _read_terminal_screen_text(handle, native=native, timeout=timeout)
    if screen_text is None:
        raise Refused(
            'coordinator_active',
            detail=f'Prior coordinator pane {handle} did not return a complete rendered screen.',
        )
    verdict = qh.verify_coordinator_content_refusal(expected_agent, screen_text=screen_text, worktree=wt)
    if verdict.get('status') == 'unproved':
        raise Refused(
            'coordinator_content_refusal_unproved',
            detail=_content_refusal_unproved_detail(handle, verdict.get('reason')),
        )
    if verdict.get('status') != 'confirmed':
        raise Refused(
            'coordinator_active',
            detail=f'Prior coordinator pane {handle} does not show a current verified {expected_agent} content refusal.',
        )
    if isinstance(expected_proof, dict):
        if (verdict.get('session_id') != expected_proof.get('session_id')
                or verdict.get('turn_id') != expected_proof.get('turn_id')
                or verdict.get('size') != expected_proof.get('size')
                or verdict.get('mtime_ns') != expected_proof.get('mtime_ns')):
            raise Refused(
                'coordinator_active',
                detail=f'Prior coordinator pane {handle} rollout turn changed before close.',
            )
    # Tightest caller-side recheck right before Orca's non-atomic close: holder, idle, and rollout turn unchanged.
    if _run_coordinator_holder(norm_run, native=native, timeout=timeout) != handle:
        raise Refused(
            'coordinator_active',
            detail=f'Prior coordinator pane {handle} lost Run {norm_run} holder binding during close-boundary verification.',
        )
    if not _terminal_is_idle(handle, native=native, timeout=timeout):
        raise Refused(
            'coordinator_active',
            detail=f'Prior coordinator pane {handle} became active during close-boundary screen verification.',
        )
    if expected_agent == 'codex':
        recheck = qh.read_codex_rollout_latest_turn(verdict['session_id'], worktree=wt)
        if (recheck.get('status') != 'cyber_policy'
                or recheck.get('turn_id') != verdict.get('turn_id')
                or recheck.get('size') != verdict.get('size')
                or recheck.get('mtime_ns') != verdict.get('mtime_ns')):
            raise Refused(
                'coordinator_active',
                detail=f'Prior coordinator pane {handle} rollout advanced during close-boundary verification.',
            )
    return verdict


def _run_coordinator_binding(run_id, *, native=None, timeout=COORDINATOR_RECEIPT_CALL_TIMEOUT):
    """Read the current Orca Run (coordinator_handle, coordinator_pane_key) for `run_id`, or (None, None)."""
    if not isinstance(run_id, str) or not run_id:
        return None, None
    with contextlib.suppress(OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
        run_reply = _local_call(native, 'orchestration', 'run-show', '--id', run_id, '--full', timeout=timeout)
        run_obj = run_reply.get('run') if isinstance(run_reply, dict) else None
        if not isinstance(run_obj, dict):
            return None, None
        raw_holder = run_obj.get('coordinator_handle')
        holder = raw_holder if isinstance(raw_holder, str) and HANDLE.fullmatch(raw_holder) else None
        raw_pk = run_obj.get('coordinator_pane_key')
        pane_key = raw_pk.strip() if isinstance(raw_pk, str) and raw_pk.strip() else None
        return holder, pane_key
    return None, None


def standing_seat_run_label(run_obj):
    """Name the Director, lead or Analyst seat whose own Run this is, or None (#1286).

    OS names each standing seat's Run after the seat, so the name still tells when the Run has no holder.
    """
    name = run_obj.get('objective') if isinstance(run_obj, dict) else None
    if not isinstance(name, str):
        return None
    standing = name == 'Director' or name.startswith(ANALYST_LABEL) or re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]* lead', name)
    return name[:120] if standing else None


def standing_seat_run_detail(run_id, label):
    return (f'Run {run_id} is the own Run of the standing seat "{label}"; resuming this objective would take it away. '
            'That seat continues the objective from its own tab, or the lead gives the objective its own Run.')


def _refuse_standing_seat_run(run_id, run_obj):
    if label := standing_seat_run_label(run_obj):
        raise Refused('coordinator_run_standing', detail=standing_seat_run_detail(run_id, label))


def _run_coordinator_holder(run_id, *, native=None, timeout=COORDINATOR_RECEIPT_CALL_TIMEOUT, raise_on_error: bool = False):
    """Read the current Orca Run coordinator_handle for `run_id`, or None if unavailable (or raise Refused when raise_on_error)."""
    if not isinstance(run_id, str) or not run_id:
        return None
    if not raise_on_error:
        holder, _ = _run_coordinator_binding(run_id, native=native, timeout=timeout)
        return holder
    try:
        run_reply = _local_call(native, 'orchestration', 'run-show', '--id', run_id, '--full', timeout=timeout)
    except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
        raise Refused(
            'coordinator_active',
            detail=f'Could not verify current Run {run_id} coordinator holder; refusing absent-seat recovery.',
        ) from None
    run_obj = run_reply.get('run') if isinstance(run_reply, dict) else None
    if not isinstance(run_obj, dict) or (run_obj.get('id') is not None and run_obj.get('id') != run_id):
        raise Refused(
            'coordinator_active',
            detail=f'Orca returned an unreadable Run {run_id} reply; refusing absent-seat recovery.',
        )
    _refuse_standing_seat_run(run_id, run_obj)
    raw_holder = run_obj.get('coordinator_handle')
    if raw_holder is None or raw_holder == '':
        return None
    if isinstance(raw_holder, str) and HANDLE.fullmatch(raw_holder):
        return raw_holder
    raise Refused(
        'coordinator_active',
        detail=f'Orca returned a malformed coordinator_handle for Run {run_id}; refusing absent-seat recovery.',
    )


def refuse_held_run(run_id, own_handle):
    """`pod resume` takes a Run from whoever holds it: stop for a standing seat's Run, or one another open tab holds."""
    holder = _run_coordinator_holder(run_id, raise_on_error=True)
    if holder is None or holder == own_handle:
        return
    shown = _LocalOrcaAdapter().orca('terminal', 'show', '--terminal', holder)
    if shown.get('ok'):
        gone = ((shown.get('result') or {}).get('terminal') or {}).get('connected') is False
    else:
        gone = not shown.get('outage') and shown.get('code') in ('terminal_not_found', 'terminal_handle_stale')
    if not gone:
        raise Refused('coordinator_active', detail=f'Run {run_id} is still held by {holder}; ask your lead who continues it.')


def _read_active_coordinator_handoff(worktree, terminal):
    """Return an unexpired single-use launch handoff bound to this exact live pane, or None."""
    from om_roles_thin import read_status_file

    try:
        binding = coordinator_terminal_binding(terminal)
        handoff = read_status_file(coordinator_handoff_path(worktree, binding['handle']))
    except (OSError, ValueError, KeyError, TypeError, Refused):
        return None
    if (not _valid_coordinator_handoff(handoff)
            or handoff['boot_id'] != boot_id()
            or boottime() > handoff['expires_at']
            or handoff['worktree'] != str(worktree)
            or handoff['terminal'] != binding):
        return None
    return handoff


def _read_booting_coordinator_receipt(worktree, terminal, placement):
    """Return a published receipt whose launcher PID is still live pre-execve on this exact pane, or None."""
    from om_roles_thin import read_status_file

    try:
        binding = coordinator_terminal_binding(terminal)
        if not _valid_coordinator_placement(placement):
            return None
        rec = read_status_file(coordinator_status_path(worktree, binding['handle']))
        if (not _valid_coordinator_record(rec)
                or rec['boot_id'] != boot_id()
                or rec['placement'] != placement
                or rec['terminal'] != binding):
            return None
        if identity(rec['process']['pid'], proc=PROC, live=True) == rec['process']:
            return rec
    except (OSError, ValueError, KeyError, TypeError, Refused, RecursionError):
        return None
    return None


def _default_coordinator_route_for_agent(agent):
    """Return the canonical coordinator fallback-chain route for `agent`, or None."""
    from om_roles_thin import COORDINATOR_DEFAULT_ROUTES

    for route in COORDINATOR_DEFAULT_ROUTES:
        if route.get('agent') == agent:
            return dict(route)
    return None


def _infer_refusal_reason_provider(reason):
    """Return the single provider explicitly named in a refusal reason, or None if generic/ambiguous."""
    if not isinstance(reason, str) or not reason.strip():
        return None
    low = reason.lower()
    found = set()
    if (re.search(r'\b(codex|openai|chatgpt|daybreak)\b', low)
            or re.search(r"this content can['\u2019]t be shown", low)
            or 'we take extra care with some cybersecurity requests' in low):
        found.add('codex')
    if re.search(r'\b(antigravity|agy|gemini)\b', low):
        found.add('antigravity')
    if re.search(r'\b(claude|anthropic)\b', low):
        found.add('claude')
    return next(iter(found)) if len(found) == 1 else None


_WORKER_TITLE_PREFIXES = (
    'worker-', 'Implementer │', 'Reviewer │', 'Scout │', 'Builder │',
    'Builder (', 'Reviewer (', 'Scout (', 'Designer │', 'Challenger │',
)
_RAW_WORKER_TITLE = re.compile(r'\[[^\s\[\]]+:a[1-9][0-9]*\](?:\s|$)')


def is_worker_title(title):
    """A worker's own tab title, or the raw one Orca gives it before Pod names the tab: `[issue-1333:a4] scout …`."""
    return isinstance(title, str) and (title.startswith(_WORKER_TITLE_PREFIXES) or bool(_RAW_WORKER_TITLE.match(title)))


def _is_worker_terminal(term, *, active_worker_handles=None):
    """Return True when a live terminal belongs to an Orca worker rather than a coordinator."""
    handle = term.get('handle')
    if active_worker_handles and handle in active_worker_handles:
        return True
    if term.get('workerId') or term.get('taskId'):
        return True
    return is_worker_title(term.get('title'))


def _extract_worker_handles(rows):
    """Extract all valid terminal handles from Orca `orchestration worker-list` rows."""
    handles = set()
    if not isinstance(rows, list):
        return handles
    for row in rows:
        if not isinstance(row, dict):
            continue
        for key in ('agentTerminalHandle', 'terminalHandle', 'terminal_handle', 'terminal'):
            val = row.get(key)
            if isinstance(val, str) and HANDLE.fullmatch(val):
                handles.add(val)
        res = row.get('resource')
        if isinstance(res, dict):
            val = res.get('terminalHandle')
            if isinstance(val, str) and HANDLE.fullmatch(val):
                handles.add(val)
    return handles


def _active_worker_handles(native=None, *, run_id=None, timeout=COORDINATOR_RECEIPT_CALL_TIMEOUT):
    """Best-effort paged set of Orca worker terminal handles (active, reclaimable, retained)."""
    handles = set()
    deadline = time.monotonic() + float(timeout)
    cursor = None
    seen_cursors = set()
    for _ in range(20):
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        argv = ['orchestration', 'worker-list', '--full', '--limit', '100']
        if isinstance(run_id, str) and run_id:
            argv.extend(['--run', run_id])
        if cursor is not None:
            argv.extend(['--cursor', cursor])
        try:
            reply = _local_call(native, *argv, timeout=min(COORDINATOR_RECEIPT_CALL_TIMEOUT, rem))
        except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
            break
        if not isinstance(reply, dict):
            break
        handles.update(_extract_worker_handles(reply.get('workers')))
        page = reply.get('page') if isinstance(reply.get('page'), dict) else {}
        next_cursor = reply.get('nextCursor') or page.get('nextCursor')
        if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
            break
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    return handles


def _looks_like_bare_shell_screen(tail, *, status='running'):
    """Return True only when a non-empty read screen shows a single idle bare shell prompt (no unread output)."""
    if not isinstance(tail, list):
        return False
    lines = [line.strip() for line in tail if isinstance(line, str) and line.strip()]
    if len(lines) != 1:
        return False
    line = lines[0]
    if line.startswith(('>>>', '...', 'In [')):
        return False
    if status == 'exited':
        return line.lower() in ('exit', 'logout')
    return len(line) >= 2 and line.endswith(('$', '#', '%', '❯', ''))


def _exited_agy_shell(term, *, native=None):
    """Prove an empty, child-free shell even when Orca retains the exited agy session's activity."""
    from om_roles_thin import composer_gap

    try:
        binding = coordinator_terminal_binding(term)
        handle = binding['handle']
        if (handle == os.environ.get('ORCA_TERMINAL_HANDLE')
                or term.get('executionHostId') != 'local'
                or term.get('connected') is not True or term.get('orphaned') is True
                or term.get('agentIdentity') not in ('antigravity', 'agy', None, '', 'shell')
                or term.get('draft') or term.get('pendingInput') or term.get('busy') is True):
            return None
        read = _local_call(native, 'terminal', 'read', '--terminal', handle, '--screen', '--limit', '2000',
                           timeout=COORDINATOR_RECEIPT_CALL_TIMEOUT)
        frame = read.get('terminal') if isinstance(read, dict) else None
        shell_pane = dict(binding, agentIdentity='shell')
        if composer_gap(frame, shell_pane) is None:
            shell = _startup_shell_process(binding, _startup_pty_root(native, binding))
            if shell is not None:
                return binding, shell
    except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
        pass
    return None


def _close_stale_bare_shells(worktree, candidates, *, keep_handles, native=None,
                             timeout=COORDINATOR_PANES_SCAN_TIMEOUT):
    """Close stale bare-shell tabs in `worktree` ONLY after reading each tab and verifying an idle shell prompt."""
    closed = []
    if not candidates:
        return closed
    wt_str = str(worktree)
    deadline = time.monotonic() + float(timeout)
    keep = set(keep_handles or ())
    caller_handle = os.environ.get('ORCA_TERMINAL_HANDLE')
    if isinstance(caller_handle, str) and HANDLE.fullmatch(caller_handle):
        keep.add(caller_handle)
    for term in candidates:
        if not isinstance(term, dict):
            continue
        handle = term.get('handle')
        if (not isinstance(handle, str) or not HANDLE.fullmatch(handle) or handle in keep
                or term.get('executionHostId') != 'local' or term.get('connected') is not True
                or term.get('orphaned') is True or term.get('worktreePath') != wt_str
                or term.get('agentIdentity')):
            continue
        aw = term.get('agentWait')
        if isinstance(aw, dict) and str(aw.get('state') or '').lower() in ('running', 'working', 'busy'):
            continue
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        try:
            read_rep = _local_call(
                native, 'terminal', 'read', '--terminal', handle, '--screen', '--limit', '40',
                timeout=min(COORDINATOR_RECEIPT_CALL_TIMEOUT, rem),
            )
        except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
            continue
        read_term = read_rep.get('terminal') if isinstance(read_rep, dict) else None
        if (not isinstance(read_term, dict)
                or read_term.get('handle') != handle
                or read_term.get('source') != 'screen'
                or read_term.get('truncated') is not False
                or read_term.get('limited') is not False
                or read_term.get('draft')):
            continue
        status = read_term.get('status')
        if status not in ('running', 'exited'):
            continue
        if not _looks_like_bare_shell_screen(read_term.get('tail'), status=status):
            continue
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        with contextlib.suppress(OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
            _local_call(
                native, 'terminal', 'close', '--terminal', handle,
                timeout=min(COORDINATOR_RECEIPT_CALL_TIMEOUT, rem),
            )
            closed.append(handle)
    return closed


def _record_coordinator_adoption(worktree, terminal, objective_id, route, *, run=None, session=None, lead_run=None,
                                 effect_check=None):
    """Persist an owner-private adoption marker bound to boot_id, handle, incarnationId, and objective.

    With `run` and `session` it also keeps the conversation that was proved live in this pane, for a recovery that is
    about to end it. With `run` and `lead_run` it keeps who launched that Run's coordinator, because an adopted pane has
    no launch receipt. `effect_check` is asked right before the write, and its refusal goes to the caller."""
    from om_roles_thin import RecordError, _give_to_owner, status_directory

    handle = terminal.get('handle') if isinstance(terminal, dict) else None
    inc = terminal.get('incarnationId') if isinstance(terminal, dict) else None
    if not isinstance(handle, str) or not HANDLE.fullmatch(handle):
        return False
    path = coordinator_adopted_path(worktree, handle)
    payload = {
        'boot_id': boot_id(),
        'worktree': str(worktree),
        'handle': handle,
        'incarnationId': inc if isinstance(inc, str) else '',
        'objective': str(objective_id),
        'route': dict(route) if isinstance(route, dict) else None,
        **({'run': run, 'session': session} if run and session else {}),
        **({'run': run, 'lead_run': lead_run} if run and lead_run else {}),
    }
    raw = (json.dumps(payload, sort_keys=True) + '\n').encode('utf-8')
    if effect_check:
        effect_check()
    try:
        dir_fd = status_directory(path.parent, create=True)
        try:
            tmp_name = f'.{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}'
            fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dir_fd)
            try:
                _give_to_owner(fd)
                os.write(fd, raw)
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp_name, path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            return True
        finally:
            os.close(dir_fd)
    except (OSError, ValueError, KeyError, TypeError, Refused, RecordError):
        return False


def _is_coordinator_adopted(worktree, terminal, objective_id=None):
    """Return True when this exact restored pane incarnation was already adopted in this boot."""
    from om_roles_thin import RecordError, read_status_file

    handle = terminal.get('handle') if isinstance(terminal, dict) else None
    inc = terminal.get('incarnationId') if isinstance(terminal, dict) else None
    if not isinstance(handle, str) or not HANDLE.fullmatch(handle):
        return False
    try:
        rec = read_status_file(coordinator_adopted_path(worktree, handle))
    except (OSError, ValueError, KeyError, TypeError, Refused, RecordError):
        return False
    if (not isinstance(rec, dict)
            or rec.get('boot_id') != boot_id()
            or rec.get('worktree') != str(worktree)
            or rec.get('handle') != handle
            or rec.get('incarnationId') != (inc if isinstance(inc, str) else '')):
        return False
    if objective_id is not None and rec.get('objective') != str(objective_id):
        return False
    return True


def _recorded_coordinator_session(worktree, terminal, objective_id, run_id):
    """The conversation a recovery proved live in this exact pane before it ended it, or None.

    Its receipt never named one, and after `/exit` nothing live does. A later boot changes neither fact."""
    from om_roles_thin import read_status_file

    try:
        marker = read_status_file(coordinator_adopted_path(worktree, terminal['handle']))
    except (OSError, ValueError, RecursionError):
        return None
    seat = {'worktree': str(worktree), 'handle': terminal['handle'], 'incarnationId': terminal['incarnationId'],
            'objective': str(objective_id), 'run': run_id}
    if not isinstance(marker, dict) or any(marker.get(key) != value for key, value in seat.items()):
        return None
    session = marker.get('session')
    return session if isinstance(session, str) and UUID.fullmatch(session) else None


def _worktree_open_objective_run(worktree, *, pod_status_reader=None, timeout=5.0, include_unbound=False,
                                 check_tier=False):
    """Best-effort lookup of an open Pod objective's Run ID for `worktree`."""
    import om_core as c
    import om_pod_reads as pod_reads

    try:
        if callable(pod_status_reader):
            status = pod_status_reader(worktree)
        else:
            home_path = pathlib.Path(c.HOME)
            scoped_env = {}
            for key in ('POD_STATE_HOME', 'XDG_STATE_HOME'):
                val = os.environ.get(key)
                if val:
                    try:
                        if pathlib.Path(val).is_relative_to(home_path):
                            scoped_env[key] = val
                    except ValueError:
                        pass
            if not pod_reads.pod_objectives_home(env=scoped_env, home=home_path).is_dir():
                return None
            status = _read_worktree_pod_status(worktree, timeout=timeout)
    except (OSError, ValueError, KeyError, TypeError, Refused, pod_reads.Problem, subprocess.TimeoutExpired):
        return None
    if isinstance(status, dict) and status.get('state') == 'open':
        if check_tier:
            tier, issue_texts = _coordinator_objective_tier_inputs(worktree, status)
            if issue_texts:
                _require_coordinator_complex_label(tier, *issue_texts, project=direct_worktree(worktree)[0])
        run_id = status.get('run')
        if isinstance(run_id, str) and run_id.strip():
            return run_id.strip()
        if include_unbound:
            return ''
    return None


class _CoordinatorRecoveryRoute(dict):
    """Coordinator route dict carrying the job's reserved_tier separately from the selected model."""
    __slots__ = ('reserved_tier', 'approved_out_of_chain')

    def __init__(self, route, *, reserved_tier=None, approved_out_of_chain=False):
        super().__init__(route)
        self.reserved_tier = reserved_tier if reserved_tier in ('standard', 'complex') else None
        self.approved_out_of_chain = bool(approved_out_of_chain)

    def copy(self):
        return _CoordinatorRecoveryRoute(
            self,
            reserved_tier=self.reserved_tier,
            approved_out_of_chain=self.approved_out_of_chain,
        )


def _route_reserved_tier(route):
    if isinstance(route, _CoordinatorRecoveryRoute) and route.reserved_tier in ('standard', 'complex'):
        return route.reserved_tier
    return None


def _route_approved_out_of_chain(route):
    return isinstance(route, _CoordinatorRecoveryRoute) and route.approved_out_of_chain is True


def _assess_kept_coordinator_route(route, *, reserved_tier=None, now=None,
                                   pod_config_reader=None, quota_reader=None, claude_reader=None, coming_back=False):
    """Evaluate whether a coordinator's recorded route is still eligible right now.

    A pause in Pod counts also when the usage cannot be read. For a seat that is `coming_back`, usage of its own provider
    that is too old counts as unread."""
    import om_pod_reads as pod_reads
    import om_quota_handoff as qh
    from om_roles_thin import COORDINATOR_ROUTES_BY_TIER, coordinator_route_tier

    route_tier = coordinator_route_tier(route)
    tier = (
        reserved_tier if reserved_tier in ('standard', 'complex')
        else (_route_reserved_tier(route) or route_tier)
    )
    chain = COORDINATOR_ROUTES_BY_TIER[tier]
    outside_reserved_chain = (route_tier != tier)

    now = None if now is None else float(now)
    if outside_reserved_chain:
        raw_cfg = _read_pod_config_raw(pod_config_reader=pod_config_reader)
        holds = (
            raw_cfg
            if isinstance(raw_cfg, dict) and 'paused_agents' in raw_cfg and 'soft_drained_agents' in raw_cfg and 'ok' in raw_cfg
            else qh.parse_pod_config_holds(raw_cfg, now=now)
        )
        if isinstance(holds, dict) and holds.get('ok') is False:
            raise Refused('pod_config_' + str(holds.get('code') or 'unreadable'))
        parsed_routes = pod_reads.routes(raw_cfg)
        if parsed_routes is None or not parsed_routes.has(route['agent'], route['model'], route['effort']):
            return False, None
    else:
        holds = _read_pod_holds(pod_config_reader=pod_config_reader, now=now)
        if isinstance(holds, dict) and holds.get('ok') is False:
            raise Refused('pod_config_' + str(holds.get('code') or 'unreadable'))
    quota = _read_coordinator_quota(quota_reader=quota_reader, now=now)
    quota_now = time.time() if now is None else now
    if callable(claude_reader):
        claude_reading = claude_reader()
    elif qh._claude_weekly_from_sources(None, quota, quota_now).get('stage') == 'unknown':
        claude_reading = _read_coordinator_claude_usage()
    else:
        claude_reading = None
    decision_now = time.time() if now is None else now
    claude_info = qh._claude_weekly_from_sources(claude_reading, quota, decision_now)
    claude_rem = claude_info.get('remaining_percent')
    step = qh.assess_coordinator_step(
        route,
        holds=holds,
        quota_snapshot=quota,
        claude_reading=claude_reading,
        now=decision_now,
    )
    reasons = set(step['reasons'])
    unread = (not isinstance(quota, dict) or quota.get('ok') is not True
              or coming_back and reasons and all(reason.endswith('_quota_unreadable') for reason in reasons))
    if unread and not reasons & {'pod_paused', 'pod_drained'}:
        raise Refused('coordinator_quota_unreadable')
    if not step.get('eligible'):
        return False, None
    step_index = next(
        (idx + 1 for idx, item in enumerate(chain) if item == route),
        None,
    )
    return True, {
        'ok': True,
        'code': 'ok',
        'selected': dict(route),
        'step_index': step_index or 1,
        'fallback': False,
        'kept_route': True,
        **({'reserved_tier': tier} if tier in ('standard', 'complex') else {}),
        'steps': [step],
        'skips': [],
        'claude_weekly_remaining': claude_rem,
    }


def select_coordinator_recovery_route(recorded_route, *, reserved_tier=None, refused_agents=(), refusal_kind=None,
                                      now=None, pod_config_reader=None,
                                      quota_reader=None, claude_reader=None):
    """Keep an eligible recorded step or select another step of its reserved tier."""
    from om_roles_thin import coordinator_route_tier, is_named_standard_sol

    route_tier = coordinator_route_tier(recorded_route)
    tier = (
        reserved_tier if reserved_tier in ('standard', 'complex')
        else (_route_reserved_tier(recorded_route) or coordinator_route_tier(recorded_route, recorded=True))
    )

    options = dict(now=now, pod_config_reader=pod_config_reader,
                   quota_reader=quota_reader, claude_reader=claude_reader)
    allow_kept = (
        not refused_agents
        and (
            (route_tier is not None and route_tier == tier)
            or (valid_coordinator_route(recorded_route) and tier in ('standard', 'complex')
                and (_route_approved_out_of_chain(recorded_route)
                     or (tier == 'standard' and is_named_standard_sol(recorded_route))))
        )
    )
    if allow_kept:
        kept, selection = _assess_kept_coordinator_route(recorded_route, reserved_tier=tier, **options)
        if kept:
            return selection
    if tier in ('standard', 'complex'):
        options['tier'] = tier
    decision = select_coordinator_launch_route(refused_agents=refused_agents, refusal_kind=refusal_kind, **options)
    if tier in ('standard', 'complex') and isinstance(decision, dict) and 'reserved_tier' not in decision:
        decision = dict(decision, reserved_tier=tier)
    return decision


def _worktree_coordinator_panes(worktree, *, native=None, run_id=None, run_holder=_UNSET, objective=None,
                                timeout=COORDINATOR_PANES_SCAN_TIMEOUT, return_bare_shells=False,
                                include_screen=False, inventory=None, terminals=None):
    """Return live connected coordinator panes in `worktree` (receipted, booting, Run holder, or restored).

    `inventory` (`worktree ps`) and `terminals` (every `terminal list` row) let Watch read both once for all its
    seats (#1293). They only find candidates: a caller that acts on a pane reads it again without them.
    """
    import om_agents
    from om_orca_names import ORCA_SNAPSHOT_LIMIT, _rows

    wt_str = str(worktree)
    receipt_scope = {'objective': objective, 'run': run_id} if objective is not None else {}
    deadline = time.monotonic() + float(timeout)

    def _call_budget():
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise Refused(
                'coordinator_launch_unproved',
                detail='Timed out inspecting existing coordinator panes in worktree.',
            )
        return min(COORDINATOR_RECEIPT_CALL_TIMEOUT, rem)

    inv = (
        _local_call(native, 'worktree', 'ps', '--limit', str(ORCA_SNAPSHOT_LIMIT), timeout=_call_budget())
        if inventory is None else inventory
    )
    effective_holder = (
        _run_coordinator_holder(run_id, native=native, timeout=_call_budget())
        if run_holder is _UNSET else run_holder
    )
    by_handle = {t['handle']: t for t in terminals or () if isinstance(t, dict) and isinstance(t.get('handle'), str)}

    def show(handle):
        if terminals is not None:
            return by_handle.get(handle)
        shown = _local_call(native, 'terminal', 'show', '--terminal', handle, timeout=_call_budget())
        return shown.get('terminal') if isinstance(shown, dict) else None

    try:
        if terminals is not None:
            raw_terms = [t for t in by_handle.values() if t.get('worktreePath') == wt_str]
        else:
            term_list = _local_call(native, 'terminal', 'list', '--worktree', 'path:' + wt_str, timeout=_call_budget())
            raw_terms = _rows(term_list, 'terminals')
    except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
        raw_terms = []
        for row in _rows(inv, 'worktrees'):
            if isinstance(row, dict) and row.get('path') == wt_str and isinstance(row.get('terminals'), list):
                raw_terms.extend(t for t in row['terminals'] if isinstance(t, dict))

    panes = []
    bare_shells = []
    seen = set()
    worker_handles = None

    def route_hint(agent):
        route = _latest_stored_coordinator_receipt_route(worktree, agent=agent)
        return dict(route) if route is not None else _default_coordinator_route_for_agent(agent)

    for row in raw_terms:
        if not isinstance(row, dict):
            continue
        handle = row.get('handle')
        if not isinstance(handle, str) or not HANDLE.fullmatch(handle) or handle in seen:
            continue
        seen.add(handle)
        shown = None
        _call_budget()
        with contextlib.suppress(OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
            shown = show(handle)
        term = shown if isinstance(shown, dict) else row
        if (term.get('executionHostId') != 'local'
                or term.get('connected') is not True
                or term.get('orphaned') is True
                or term.get('worktreePath') != wt_str
                or reserved_role_worktree_reason(term.get('worktreePath'), branch=term.get('branch')) is not None):
            continue
        _, placement = coordinator_workspace(term, inv)
        receipt = read_coordinator_launch(term, placement) if placement is not None else None
        handoff = _read_active_coordinator_handoff(worktree, term) if receipt is None else None
        booting_receipt = (
            _read_booting_coordinator_receipt(worktree, term, placement)
            if (receipt is None and handoff is None and placement is not None) else None
        )
        is_holder = (effective_holder is not None and handle == effective_holder)
        raw_agent = term.get('agentIdentity')
        norm_agent = (
            om_agents.normalize(raw_agent.strip())
            if isinstance(raw_agent, str) and raw_agent.strip() else None
        )
        restored = False
        if receipt is None and handoff is None and booting_receipt is None and not is_holder:
            if norm_agent is not None and om_agents.is_agent(norm_agent):
                if worker_handles is None:
                    worker_handles = _active_worker_handles(native=native, run_id=run_id, timeout=_call_budget())
                if _is_worker_terminal(term, active_worker_handles=worker_handles):
                    continue
                restored = True
            else:
                if return_bare_shells and not norm_agent:
                    if worker_handles is None:
                        worker_handles = _active_worker_handles(native=native, run_id=run_id, timeout=_call_budget())
                    if not _is_worker_terminal(term, active_worker_handles=worker_handles):
                        bare_shells.append(term)
                continue
        elif receipt is None and handoff is None and booting_receipt is None and is_holder:
            restored = True
        booting = (handoff is not None or booting_receipt is not None)
        route = (
            _receipt_recovery_route(receipt, **receipt_scope) if receipt is not None
            else _receipt_recovery_route(handoff, **receipt_scope) if handoff is not None
            else _receipt_recovery_route(booting_receipt, **receipt_scope) if booting_receipt is not None
            else None
        )
        if route is None:
            stored = _stored_coordinator_receipt_route(worktree, handle, **receipt_scope)
            if stored is not None and (norm_agent is None or stored['agent'] == norm_agent):
                route = stored
            elif norm_agent is not None:
                route = route_hint(norm_agent)
        agent = route['agent'] if route is not None else norm_agent
        idle = False if booting else _terminal_is_idle(handle, native=native, term_raw=term, timeout=_call_budget())
        quota_banner = (
            None if booting or idle
            else _quota_dead_banner(term, agent, native=native, timeout=_call_budget(), read_screen=False)
        )
        pane_row = {
            'terminal': term,
            'receipt': receipt,
            'route': route,
            'reserved_tier': _route_reserved_tier(route),
            'placement': placement,
            'agent': agent,
            'idle': idle or quota_banner is not None,
            'quota_banner': quota_banner,
            'booting': booting,
            'has_handoff': handoff is not None,
            'restored': restored,
            'is_holder': is_holder,
            'other_worktree': False,
        }
        panes.append(pane_row)

    if effective_holder is not None and effective_holder not in seen:
        holder_term = None
        with contextlib.suppress(OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
            holder_term = show(effective_holder)
        if (isinstance(holder_term, dict)
                and holder_term.get('executionHostId') == 'local'
                and holder_term.get('connected') is True
                and holder_term.get('orphaned') is not True
                and reserved_role_worktree_reason(holder_term.get('worktreePath'), branch=holder_term.get('branch')) is None):
            raw_agent = holder_term.get('agentIdentity')
            norm_agent = (
                om_agents.normalize(raw_agent.strip())
                if isinstance(raw_agent, str) and raw_agent.strip() else None
            )
            in_wt = (holder_term.get('worktreePath') == wt_str)
            route = (
                _stored_coordinator_receipt_route(worktree, effective_holder, **receipt_scope)
                or (route_hint(norm_agent) if in_wt and norm_agent else None)
                or (_default_coordinator_route_for_agent(norm_agent) if norm_agent else None)
            )
            idle = (
                _terminal_is_idle(effective_holder, native=native, term_raw=holder_term, timeout=_call_budget())
                if in_wt else False
            )
            holder_agent = route['agent'] if route is not None else norm_agent
            quota_banner = (
                _quota_dead_banner(holder_term, holder_agent, native=native, timeout=_call_budget(), read_screen=False)
                if in_wt and not idle else None
            )
            pane_row = {
                'terminal': holder_term,
                'receipt': None,
                'route': route,
                'reserved_tier': _route_reserved_tier(route),
                'agent': holder_agent,
                'idle': idle or quota_banner is not None,
                'quota_banner': quota_banner,
                'booting': False,
                'has_handoff': False,
                'restored': in_wt,
                'is_holder': True,
                'other_worktree': not in_wt,
            }
            panes.append(pane_row)

    # Run optional rendered-screen reads ONLY after all mandatory terminal inventory & holder discovery
    # completes, so a slow screen read can never starve _call_budget() for remaining panes (a8.5).
    # A busy pane whose preview lost the banner is checked on its screen here too (#1284).
    for pane_row in panes:
        rem = deadline - time.monotonic()
        if (pane_row.get('other_worktree') or pane_row.get('booting') or pane_row.get('idle')
                or pane_row.get('quota_banner') or rem <= 0):
            continue
        with contextlib.suppress(OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
            banner = _quota_dead_banner(
                pane_row['terminal'], pane_row.get('agent'), native=native,
                timeout=min(COORDINATOR_RECEIPT_CALL_TIMEOUT, rem),
            )
            if banner is not None:
                pane_row.update(idle=True, quota_banner=banner)
    if include_screen:
        for pane_row in panes:
            screen_text = None
            rem = deadline - time.monotonic()
            pane_handle = pane_row['terminal']['handle']
            if not pane_row.get('other_worktree') and pane_row.get('idle') and rem > 0:
                with contextlib.suppress(OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
                    screen_text = _read_terminal_screen_text(
                        pane_handle, native=native, timeout=min(COORDINATOR_RECEIPT_CALL_TIMEOUT, rem),
                    )
            pane_row['screen_text'] = screen_text

    if return_bare_shells:
        return panes, bare_shells
    return panes


def _receipt_recovery_route(record, *, objective=None, run=None):
    from om_roles_thin import (
        COORDINATOR_DEFAULT_ROUTES,
        COORDINATOR_ROUTES_BY_TIER,
        coordinator_route_tier,
        coordinator_route_tiers,
    )

    route = record['route']
    if objective is not None and (
        record.get('objective') not in (None, objective) or record.get('run') not in (None, run)
    ):
        return dict(route)
    approval_in_scope = objective is None or (
        run is not None and record.get('objective') == objective and record.get('run') == run
    )
    route_tier = coordinator_route_tier(route, recorded=True)
    rs = record.get('route_switch')
    if isinstance(rs, dict) and rs.get('reserved_tier') in ('standard', 'complex'):
        return _CoordinatorRecoveryRoute(
            route, reserved_tier=rs['reserved_tier'],
            approved_out_of_chain=approval_in_scope and rs.get('in_chain') is False,
        )
    if record.get('reserved_tier') in ('standard', 'complex'):
        rec_tier = record['reserved_tier']
        # The writer leaves `tier` out only for a route that was no chain step then, so j3w1 approved it (#1288).
        # That holds after the chains change, except for a model that no current step uses (#1287).
        in_use = any(step['model'] == route['model'] for chain in COORDINATOR_ROUTES_BY_TIER.values() for step in chain)
        return _CoordinatorRecoveryRoute(
            route, reserved_tier=rec_tier,
            approved_out_of_chain=(approval_in_scope and record.get('tier') != rec_tier
                                   and (in_use or rec_tier not in coordinator_route_tiers(route, recorded=True))),
        )
    if record.get('tier') in ('standard', 'complex'):
        return _CoordinatorRecoveryRoute(route, reserved_tier=record['tier'])
    if 'tier' not in record and route_tier == 'complex' and route.get('effort') == 'high':
        # A high-effort exception from before tiers belongs to the legacy Standard chain.
        legacy = dict(next(step for step in COORDINATOR_DEFAULT_ROUTES if step['agent'] == route['agent']))
        return _CoordinatorRecoveryRoute(legacy, reserved_tier='standard')
    return _CoordinatorRecoveryRoute(route, reserved_tier=route_tier)


def _stored_coordinator_receipt_route(worktree, handle, *, objective=None, run=None, watch_holder=False):
    """Best-effort read of the recorded route from an existing or exited coordinator receipt file."""
    from om_roles_thin import RecordError, read_status_file

    if not isinstance(handle, str) or not HANDLE.fullmatch(handle):
        return None
    try:
        rec = read_status_file(coordinator_status_path(worktree, handle))
    except (OSError, ValueError, KeyError, TypeError, Refused, RecordError):
        return None
    if (_valid_coordinator_record(rec)
            and rec['terminal']['handle'] == handle
            and rec['terminal']['worktreePath'] == str(worktree)):
        if watch_holder:
            if rec.get('objective') not in (None, objective) or rec.get('run') not in (None, run):
                return None
            # The verified Run holder also binds a legacy receipt from before either field existed.
            if 'objective' not in rec and 'run' not in rec:
                return _receipt_recovery_route(rec)
        return _receipt_recovery_route(rec, objective=objective, run=run)
    return None


def _latest_stored_coordinator_receipt_route(worktree, *, agent=None, objective=None, run=None, legacy_only=False):
    """Read the latest valid receipt route, optionally requiring the exact objective and Run."""
    from om_roles_thin import RecordError, read_status_file

    try:
        status_dir = coordinator_status_path(worktree, 'term_scan').parent
        if not status_dir.is_dir():
            return None
        entries = list(status_dir.iterdir())
    except (OSError, ValueError, KeyError, TypeError, Refused, RecordError):
        return None
    wt_str = str(worktree)
    best = None
    best_key = None
    for path in entries:
        if not path.name.endswith('.coordinator'):
            continue
        try:
            st_info = path.lstat()
            rec = read_status_file(path)
        except (OSError, ValueError, KeyError, TypeError, Refused, RecordError):
            continue
        if (not _valid_coordinator_record(rec)
                or rec['terminal']['worktreePath'] != wt_str):
            continue
        if agent is not None and rec['route']['agent'] != agent:
            continue
        if legacy_only and ('objective' in rec or 'run' in rec):
            continue
        if objective is not None and (rec.get('objective') != objective or rec.get('run') != run):
            continue
        key = (st_info.st_mtime_ns, path.name)
        if best_key is None or key > best_key:
            best_key = key
            best = _receipt_recovery_route(rec, objective=objective, run=run)
    return best


def _stored_coordinator_receipt_agent(worktree, handle):
    """Best-effort read of the recorded agent from an existing or exited coordinator receipt file."""
    route = _stored_coordinator_receipt_route(worktree, handle)
    return route['agent'] if isinstance(route, dict) else None


def _receipt_terminal_pane_key(rec):
    if not isinstance(rec, dict):
        return None
    term = rec.get('terminal')
    if not isinstance(term, dict):
        return None
    tab_id, leaf_id = term.get('tabId'), term.get('leafId')
    if isinstance(tab_id, str) and tab_id.strip() and isinstance(leaf_id, str) and leaf_id.strip():
        return f'{tab_id.strip()}:{leaf_id.strip()}'
    return None


def _stored_coordinator_receipt_pane_key(worktree, handle=None):
    """Best-effort read of tabId:leafId from the matching or latest stored coordinator receipt."""
    from om_roles_thin import RecordError, read_status_file

    wt_str = str(worktree)
    if isinstance(handle, str) and HANDLE.fullmatch(handle):
        try:
            rec = read_status_file(coordinator_status_path(worktree, handle))
            if (_valid_coordinator_record(rec)
                    and rec['terminal']['handle'] == handle
                    and rec['terminal']['worktreePath'] == wt_str):
                pk = _receipt_terminal_pane_key(rec)
                if pk:
                    return pk
        except (OSError, ValueError, KeyError, TypeError, Refused, RecordError):
            pass
    try:
        status_dir = coordinator_status_path(worktree, 'term_scan').parent
        if not status_dir.is_dir():
            return None
        entries = list(status_dir.iterdir())
    except (OSError, ValueError, KeyError, TypeError, Refused, RecordError):
        return None
    best_pk = None
    best_key = None
    for path in entries:
        if not path.name.endswith('.coordinator'):
            continue
        try:
            st_info = path.lstat()
            rec = read_status_file(path)
        except (OSError, ValueError, KeyError, TypeError, Refused, RecordError):
            continue
        if not _valid_coordinator_record(rec) or rec['terminal']['worktreePath'] != wt_str:
            continue
        pk = _receipt_terminal_pane_key(rec)
        if not pk:
            continue
        key = (st_info.st_mtime_ns, path.name)
        if best_key is None or key > best_key:
            best_key = key
            best_pk = pk
    return best_pk


def _live_terminal_pane_keys(terminals):
    """Extract live connected local tabId:leafId pane keys from `orca terminal list` rows."""
    keys = set()
    if not isinstance(terminals, list):
        return keys
    for term in terminals:
        if not isinstance(term, dict):
            continue
        if (term.get('executionHostId') not in (None, 'local')
                or term.get('connected') is not True
                or term.get('orphaned') is True):
            continue
        tab_id, leaf_id = term.get('tabId'), term.get('leafId')
        if isinstance(tab_id, str) and tab_id.strip() and isinstance(leaf_id, str) and leaf_id.strip():
            keys.add(f'{tab_id.strip()}:{leaf_id.strip()}')
    return keys


def _find_sleeping_terminal_agents(agents, terminals, *, worktree=None, worktrees=None, project=None,
                                   include_workers=False, agent_show_reader=None, exclude_empty_places=False):
    """Return local terminal agent rows from `orca agent list` that have no live pane in `orca terminal list`."""
    import om_agents

    live_pks = _live_terminal_pane_keys(terminals)
    live_handles = {
        t['handle'] for t in (terminals or ())
        if (isinstance(t, dict)
            and t.get('executionHostId') in (None, 'local')
            and t.get('connected') is True
            and t.get('orphaned') is not True
            and isinstance(t.get('handle'), str)
            and HANDLE.fullmatch(t['handle']))
    }
    wt_filter = str(worktree) if worktree is not None else None
    wt_set = {str(w) for w in worktrees} if worktrees is not None else None
    sleeping = []
    if not isinstance(agents, list):
        return sleeping
    for row in agents:
        if not isinstance(row, dict):
            continue
        if row.get('kind') != 'terminal' or row.get('hostId') not in (None, 'local'):
            continue
        wt_id = str(row.get('worktreeId') or '')
        wt_path = wt_id.split('::', 1)[1] if '::' in wt_id else ''
        if wt_filter is not None:
            if wt_path != wt_filter:
                continue
        elif wt_set is not None or project is not None:
            if wt_path not in (wt_set or ()) and not (project is not None and row.get('repo') == project):
                continue
        title = row.get('title') or ''
        if not include_workers and is_worker_title(title):
            continue
        sid = row.get('orcaSessionId')
        if not isinstance(sid, str) or not sid.strip():
            continue
        sid_clean = sid.strip()
        raw_pk = row.get('paneKey')
        pk = raw_pk.strip() if isinstance(raw_pk, str) and raw_pk.strip() else None
        if pk is not None and pk in live_pks:
            continue
        places_empty = False
        if callable(agent_show_reader):
            shown = agent_show_reader(sid_clean)
            places = shown.get('places') if isinstance(shown, dict) else None
            if places == [] and row.get('state') == 'done':
                if exclude_empty_places:
                    continue
                places_empty = True
            else:
                is_live_place = False
                place_keys = set()
                for place in places if isinstance(places, list) else ():
                    if not isinstance(place, dict):
                        continue
                    p_handle = place.get('handle')
                    p_pk = place.get('paneKey')
                    p_pk_clean = p_pk.strip() if isinstance(p_pk, str) and p_pk.strip() else None
                    if (isinstance(p_handle, str) and p_handle in live_handles) or (p_pk_clean and p_pk_clean in live_pks):
                        is_live_place = True
                        break
                    if p_pk_clean:
                        place_keys.add(p_pk_clean)
                if is_live_place:
                    continue
                if len(place_keys) != 1 or (pk is not None and pk not in place_keys):
                    if exclude_empty_places:
                        raise Refused('coordinator_active', detail='Could not verify Orca agent place before resuming.')
                    continue
                pk = next(iter(place_keys))
        raw_agent = row.get('agent')
        norm_agent = (
            om_agents.normalize(raw_agent.strip())
            if isinstance(raw_agent, str) and raw_agent.strip() else None
        )
        sleeping.append({
            'orcaSessionId': sid_clean,
            'workspace': row.get('workspace') or '',
            'worktree': wt_path,
            'worktreeId': wt_id,
            'paneKey': pk,
            'places_empty': places_empty,
            'agent': norm_agent if (norm_agent and om_agents.is_agent(norm_agent)) else None,
            'state': row.get('state') or '',
            'title': title,
        })
    return sleeping


def _match_pod_recorded_sleeping_session(sleeping_rows, *, worktree, run_holder=None, run_pane_key=None):
    """Match a sleeping Orca terminal agent to the Pod-recorded coordinator conversation in `worktree`."""
    candidates = [r for r in (sleeping_rows or ()) if not r.get('places_empty')]
    if not candidates:
        return None
    if isinstance(run_pane_key, str) and run_pane_key.strip():
        target = run_pane_key.strip()
        for row in candidates:
            if row.get('paneKey') == target:
                return row
        return None
    receipt_pk = _stored_coordinator_receipt_pane_key(worktree, run_holder)
    if receipt_pk:
        for row in candidates:
            if row.get('paneKey') == receipt_pk:
                return row
        return None
    if len(candidates) == 1:
        return candidates[0]
    return None


COORDINATOR_ASLEEP_HINT = ('Its conversation sleeps in Orca. Bring it back with its settings: '
                           'sudo omctl host orca resume-owed apply')


def _refuse_beside_sleeping_coordinator(worktree, *, run_id=None, run_holder=None, native=None):
    """Start nothing beside this job's own sleeping conversation: only the recovery brings that back, with its settings.
    Nor while Orca cannot list its agents or tabs completely: what is not seen may be that conversation."""
    from om_resume_stopped import ResumeStoppedRefused, _local_agent_inventory
    from om_start_ready import StartReadyRefused, _local_terminal_rows

    read = functools.partial(_local_call, native, timeout=COORDINATOR_RECEIPT_CALL_TIMEOUT)
    unread = (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired)
    place = ('--worktree', 'path:' + str(worktree))
    try:
        agents, tabs = _local_agent_inventory(read('agent', 'list', *place)), read('terminal', 'list', *place)
        _local_terminal_rows(tabs, include_disconnected=True)
    except (*unread, AttributeError, ResumeStoppedRefused, StartReadyRefused):
        raise Refused('terminal_list_incomplete', detail='Orca did not list this job\'s tabs and agents completely, '
                      'so nothing is started. Try again.') from None

    def show(session):
        try:
            return read('agent', 'show', session)
        except unread:
            return None

    sleeping = _find_sleeping_terminal_agents(agents, tabs['terminals'], worktree=str(worktree), agent_show_reader=show,
                                              exclude_empty_places=True)
    if sleeping and _match_pod_recorded_sleeping_session(
            sleeping, worktree=worktree, run_holder=run_holder,
            run_pane_key=_run_coordinator_binding(run_id, native=native)[1] if run_id else None):
        raise Refused('coordinator_asleep', detail=COORDINATOR_ASLEEP_HINT)


def _latest_objective_refusal(refusals, *, objective_id, run_id=None, handle=None):
    """Return the latest Pod coordinator_refusals entry scoped to the exact objective, run, and holder handle."""
    if not isinstance(refusals, list) or not isinstance(handle, str) or not HANDLE.fullmatch(handle):
        return None
    matches = []
    for entry in refusals:
        if not isinstance(entry, dict):
            continue
        if entry.get('objective') != objective_id:
            continue
        if run_id is not None and entry.get('run') != run_id:
            continue
        if entry.get('terminal') != handle:
            continue
        matches.append(entry)
    if not matches:
        return None
    matches.sort(key=lambda item: (item.get('at') or 0, item.get('fact') or 0))
    return matches[-1]


def _verify_coordinator_replacement(worktree, expected_binding, expected_route, *, native=None, deadline=None,
                                    parent_path=None, exception_card=None, expected_route_switch=None,
                                    expected_reserved_tier=None, poll_seconds=COORDINATOR_RECEIPT_POLL_SECONDS,
                                    max_polls=COORDINATOR_RECEIPT_MAX_POLLS):
    """Verify that a newly launched replacement pane is live and bound to a published matching launch receipt.

    A new Codex names its session only on its screen, so the receipt is completed from there before it is returned:
    Watch binds its later submission to a digest of exactly this receipt. When `deadline` is given, transient
    `receipt_missing` observations (while the new pane finishes writing its receipt or Orca updates `agentIdentity`)
    are polled up to `max_polls` times until `deadline` expires."""
    from om_orca_names import ORCA_SNAPSHOT_LIMIT

    def _rem():
        if deadline is None:
            return COORDINATOR_RECEIPT_CALL_TIMEOUT
        left = deadline - time.monotonic()
        if left <= 0:
            return None
        return min(COORDINATOR_RECEIPT_CALL_TIMEOUT, left)

    polls = 0
    while True:
        rem = _rem()
        if rem is None:
            return None, 'receipt_timeout'
        try:
            shown = _local_call(native, 'terminal', 'show', '--terminal', expected_binding['handle'], timeout=rem)
            live_term = shown.get('terminal') if isinstance(shown, dict) else None
            if (not isinstance(live_term, dict)
                    or live_term.get('executionHostId') != 'local'
                    or live_term.get('connected') is not True
                    or live_term.get('orphaned') is True):
                return None, 'replacement_terminal_not_live'
            live_binding = coordinator_terminal_binding(live_term)
            if live_binding != expected_binding:
                return None, 'replacement_binding_mismatch'
            rem = _rem()
            if rem is None:
                return None, 'receipt_timeout'
            inv = _local_call(native, 'worktree', 'ps', '--limit', str(ORCA_SNAPSHOT_LIMIT), timeout=rem)
            tree, placement = (coordinator_workspace(live_term, inv) if parent_path is None
                               else analyst_workspace(live_term, inv, parent_path))
            if tree is None or placement is None or tree.get('unverifiableTerminalCount') not in (None, 0):
                return None, 'replacement_placement_unverified'
            receipt = read_coordinator_launch(live_term, placement)
        except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
            return None, 'receipt_check_failed'
        if isinstance(receipt, dict):
            break
        polls += 1
        if deadline is None or poll_seconds <= 0 or polls >= max(1, int(max_polls)):
            return None, 'receipt_missing'
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, 'receipt_missing'
        time.sleep(min(float(poll_seconds), remaining))
    if receipt.get('route') != expected_route:
        return None, 'receipt_route_mismatch'
    if receipt.get('exception_card') != exception_card:
        return None, 'receipt_exception_mismatch'
    if expected_route_switch is not None and receipt.get('route_switch') != expected_route_switch:
        return None, 'receipt_route_switch_mismatch'
    if expected_reserved_tier is not None:
        receipt_rs = receipt.get('route_switch') if isinstance(receipt.get('route_switch'), dict) else {}
        actual_reserved = receipt.get('reserved_tier') or receipt_rs.get('reserved_tier') or receipt.get('tier')
        if actual_reserved != expected_reserved_tier:
            return None, 'receipt_reserved_tier_mismatch'
    if 'terminal' in receipt and receipt['terminal'] != expected_binding:
        return None, 'receipt_binding_mismatch'
    if 'boot_id' in receipt and receipt['boot_id'] != boot_id():
        return None, 'receipt_boot_mismatch'
    return _capture_and_persist_codex_coordinator_session(
        worktree, expected_binding, dict(expected_route), receipt, native=native, deadline=deadline), None


def _coordinator_start_prompt(issue_number, route, *, lead_run=None, target='main', skips=(), tier=None):
    """Have the launched coordinator open Pod with its own Orca Run."""
    from om_roles_thin import COORDINATOR_ROUTES_BY_TIER, coordinator_route_tier

    route_str = f"{route['agent']}/{route['model']}/{route['effort']}"
    tier = (
        tier if tier in ('standard', 'complex')
        else (coordinator_route_tier(route) or coordinator_route_tier(route, recorded=True) or 'standard')
    )
    chain = COORDINATOR_ROUTES_BY_TIER[tier]
    step_index = chain.index(route) + 1 if route in chain else None
    route_desc = (
        f"step {step_index} of the permanent {tier.title()} coordinator fallback chain"
        if step_index is not None
        else "explicit coordinator route"
    )
    decision = f"Coordinator launch tier: {tier}. Route: {route_str} ({route_desc})."
    if skipped := _format_selection_skips(skips):
        decision += f" Fallback: {skipped}."
    status_reader = (
        'import sys\n'
        f'sys.path.insert(0, {str(pathlib.Path(__file__).resolve().parent)!r})\n'
        'from om_pod_reads import LIMIT, successful_status, valid_status_decisions\n'
        'reply = successful_status(0, sys.stdin.buffer.read(LIMIT + 1))\n'
        'if not valid_status_decisions(reply) or reply.get("run") != sys.argv[1]:\n'
        '    sys.exit("Pod objective status did not prove the Run binding.")\n'
        'print(reply["run"])'
    )
    run_guard = (
        'import sys\n'
        f'sys.path.insert(0, {str(pathlib.Path(__file__).resolve().parent)!r})\n'
        'import om_coordinator_launch as launch\n'
        'try:\n'
        '    launch.refuse_held_run(sys.argv[1], sys.argv[2])\n'
        'except launch.Refused as error:\n'
        '    sys.exit(error.detail or str(error))'
    )
    lines = [
        f"Deliver #{issue_number}",
        "Read /usr/local/lib/om/templates/roles/coordinator.md and /etc/om/AGENTS.md.",
        "Run this block from your own pane before any other Pod command. If it fails, report the failure.",
        "```bash",
        "(",
        'set -o pipefail',
        'orca_cli="${ORCA_CLI_COMMAND:-orca}"',
        # This issue's open objective keeps its own Run: `pod open` would refuse it with not_current_owner.
        f"""open=$(pod status --local --json 2>/dev/null | jq -c 'select(.state == "open" and .run != null and (.source // "" | test("^[^ ]+#{issue_number}( |$)")))')""",
        """objective=$(jq -r '.objective' <<<"$open")""",
        'if [ -n "$objective" ]; then',
        f"""    /usr/bin/python3 -IB -c {shlex.quote(run_guard)} "$(jq -r '.run' <<<"$open")" "$ORCA_TERMINAL_HANDLE" || exit""",
        '    pod resume --objective "$objective" || exit',
        'fi',
        'reply=$("$orca_cli" orchestration run-current --environment local --full --json) || exit',
        """run=$(jq -c 'if .ok == true and (.result | has("run")) then .result.run else error("Orca Run unreadable") end' <<<"$reply") || exit""",
        'if [ "$run" = null ]; then',
        f'    reply=$("$orca_cli" orchestration run-create --environment local --objective "Deliver #{issue_number}" --full --json) || exit',
        """    run=$(jq -c '.result.run' <<<"$reply") || exit""",
        'fi',
        """run_id=$(jq -er --arg holder "$ORCA_TERMINAL_HANDLE" 'select($holder != "" and .coordinator_handle == $holder) | .id | select(type == "string" and length > 0)' <<<"$run") || exit""",
        f'[ -n "$objective" ] || pod open --issue {issue_number} --target {target} --run "$run_id" || exit',
        f'pod record --decision {shlex.quote(decision)} || exit',
        f'proved_run=$(pod status --local --json | /usr/bin/python3 -IB -c {shlex.quote(status_reader)} "$run_id") || exit',
        r'printf "%s\n" "$proved_run"',
        ")",
        "```",
        f"Route: {route_str} ({route_desc}).",
    ]
    if isinstance(lead_run, str) and lead_run:
        lines.append(f"Lead Run: {lead_run}")
    return '\n'.join(lines)


def _screen_has_agy_startup_notice(tail) -> bool:
    """Return True when rendered screen lines show a dismissible agy startup overlay ('esc to dismiss')."""
    if not isinstance(tail, list):
        return False
    joined = ' '.join(line for line in tail if isinstance(line, str))
    folded = ' '.join(joined.lower().split())
    return 'esc to dismiss' in folded and any(
        notice in folded for notice in ('auto is now the default agent mode', 'introducing gemini helium'))


def _recover_agy_startup_tui_idle(handle, *, native=None, deadline=None, wait_budget_ms=5000) -> tuple[bool, str | None, bool]:
    """If an agy startup overlay ('esc to dismiss') prevented tui-idle, return readiness, error and whether a dialog now blocks input."""
    def _rem():
        if deadline is None:
            return COORDINATOR_RECEIPT_CALL_TIMEOUT
        return deadline - time.monotonic()

    rem = _rem()
    if rem <= 0:
        return False, None, False
    try:
        read_rep = _local_call(
            native, 'terminal', 'read', '--terminal', handle, '--screen', '--limit', '40',
            timeout=min(COORDINATOR_RECEIPT_CALL_TIMEOUT, rem),
        )
    except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
        return False, None, False
    term = read_rep.get('terminal') if isinstance(read_rep, dict) else None
    if not isinstance(term, dict) or term.get('source') == 'screen-unavailable':
        return False, None, False
    if not _screen_has_agy_startup_notice(term.get('tail')):
        return False, None, False
    cleared, notice_err = _dismiss_agy_startup_notice(handle, native=native, deadline=deadline)
    if not cleared:
        return False, notice_err, False
    rem = _rem()
    if rem <= 0:
        return False, 'tui_idle_not_reached', False
    re_wait_ms = max(1, min(int(wait_budget_ms or 5000), 5000))
    try:
        waited = _local_call(
            native, 'terminal', 'wait', '--terminal', handle, '--for', 'tui-idle',
            '--timeout-ms', str(re_wait_ms),
            timeout=min(max(COORDINATOR_RECEIPT_CALL_TIMEOUT, re_wait_ms / 1000.0 + 2.0), rem),
        )
        wait_row = waited.get('wait') if isinstance(waited, dict) else None
        if isinstance(wait_row, dict) and wait_row.get('satisfied') is True and not wait_row.get('blockedReason'):
            return True, None, False
        reason = wait_row.get('blockedReason') if isinstance(wait_row, dict) else None
        return False, str(reason or 'tui_idle_not_reached'), bool(reason)
    except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired) as exc:
        return False, f'tui_wait_{type(exc).__name__}', False


def _prompt_turn_started(send_row, *, expected_handle=None) -> tuple[bool, str | None]:
    """Return `(True, None)` only when Orca confirms the prompt was accepted and started a turn."""
    if not isinstance(send_row, dict) or send_row.get('accepted') is not True:
        return False, 'prompt_not_accepted'
    if expected_handle is not None and send_row.get('handle') not in (None, expected_handle):
        return False, 'prompt_handle_mismatch'
    prompt_row = send_row.get('prompt')
    if not isinstance(prompt_row, dict):
        return False, 'prompt_not_taken'
    observation = prompt_row.get('observation')
    if observation == 'incarnation_replaced':
        return False, 'prompt_incarnation_replaced'
    if observation == 'permission':
        return False, 'prompt_permission_required'
    stages = prompt_row.get('stages')
    if isinstance(stages, list) and 'turn_started' in stages:
        return True, None
    if observation == 'turn_started':
        return True, None
    return False, 'prompt_not_taken'


def _pane_is_busy(term_raw) -> bool:
    """Return True when Orca terminal metadata reports an active/busy agent turn."""
    if not isinstance(term_raw, dict):
        return False
    aw = term_raw.get('agentWait')
    return isinstance(aw, dict) and str(aw.get('state') or '').lower() in ('running', 'working', 'busy')


def _dismiss_agy_startup_notice(handle, *, native=None, deadline=None, call_orca=None,
                                terminal_raw=None,
                                attempts=COORDINATOR_AGY_NOTICE_DISMISS_ATTEMPTS,
                                poll_seconds=COORDINATOR_AGY_NOTICE_POLL_SECONDS) -> tuple[bool, str | None]:
    """Inspect rendered screen for agy's one-time startup notice and dismiss it with verbatim Esc (max 2 tries)."""
    def call(*argv, timeout):
        if callable(call_orca):
            return call_orca(*argv, timeout=timeout)
        return _local_call(native, *argv, timeout=timeout)

    def remaining():
        if deadline is None:
            return COORDINATOR_RECEIPT_CALL_TIMEOUT
        return deadline - time.monotonic()

    rem = remaining()
    if rem <= 0:
        return False, 'agy_notice_deadline_expired'
    try:
        read_rep = call(
            'terminal', 'read', '--terminal', handle, '--screen', '--limit', '40',
            timeout=min(COORDINATOR_RECEIPT_CALL_TIMEOUT, rem),
        )
    except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
        # If the screen cannot be read, let --wait-submit decide; it still fails closed unless turn_started is observed.
        return True, None
    term = read_rep.get('terminal') if isinstance(read_rep, dict) else None
    if not isinstance(term, dict) or term.get('source') == 'screen-unavailable':
        return True, None
    if not _screen_has_agy_startup_notice(term.get('tail')):
        return True, None

    # Never send Esc to a busy pane (Esc cancels an active agent turn).
    pane_meta = terminal_raw
    if pane_meta is None:
        rem = remaining()
        if rem <= 0:
            return False, 'agy_notice_not_dismissed'
        try:
            shown = call('terminal', 'show', '--terminal', handle,
                         timeout=min(COORDINATOR_RECEIPT_CALL_TIMEOUT, rem))
        except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
            return False, 'agy_notice_not_dismissed'
        pane_meta = shown.get('terminal') if isinstance(shown, dict) else None
        if not isinstance(pane_meta, dict):
            return False, 'agy_notice_not_dismissed'
    if _pane_is_busy(pane_meta):
        return False, 'agy_pane_busy'

    for _ in range(max(1, min(COORDINATOR_AGY_NOTICE_DISMISS_ATTEMPTS, int(attempts)))):
        rem = remaining()
        if rem <= 0:
            return False, 'agy_notice_not_dismissed'
        try:
            call(
                'terminal', 'send', '--terminal', handle, '--text', '\x1b',
                timeout=min(COORDINATOR_RECEIPT_CALL_TIMEOUT, rem),
            )
        except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
            return False, 'agy_notice_dismiss_failed'
        sleep_for = min(float(poll_seconds), max(0.0, remaining()))
        if sleep_for > 0:
            time.sleep(sleep_for)
        rem = remaining()
        if rem <= 0:
            return False, 'agy_notice_not_dismissed'
        try:
            read_rep = call(
                'terminal', 'read', '--terminal', handle, '--screen', '--limit', '40',
                timeout=min(COORDINATOR_RECEIPT_CALL_TIMEOUT, rem),
            )
        except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
            return False, 'agy_notice_not_dismissed'
        term = read_rep.get('terminal') if isinstance(read_rep, dict) else None
        if (isinstance(term, dict) and term.get('source') != 'screen-unavailable'
                and not _screen_has_agy_startup_notice(term.get('tail'))):
            return True, None
    return False, 'agy_notice_not_dismissed'


def _send_coordinator_prompt(handle, prompt_text, *, agent=None, native=None, deadline=None,
                             wait_submit_seconds=COORDINATOR_PROMPT_SUBMIT_WAIT_SECONDS,
                             dismiss_agy_notice=True, terminal_raw=None, call_orca=None) -> tuple[bool, str | None]:
    """Dismiss any agy startup notice before first prompt, send with --wait-submit, and require turn_started."""
    if dismiss_agy_notice and agent in ('antigravity', 'agy'):
        cleared, notice_err = _dismiss_agy_startup_notice(
            handle, native=native, deadline=deadline, call_orca=call_orca, terminal_raw=terminal_raw,
        )
        if not cleared:
            return False, notice_err

    if deadline is not None:
        rem = deadline - time.monotonic()
        if rem <= 0:
            return False, 'prompt_deadline_expired'
        wait_s = max(1, min(int(wait_submit_seconds), max(1, int(rem - 2.0))))
        call_timeout = min(max(COORDINATOR_RECEIPT_CALL_TIMEOUT, wait_s + 5.0), rem)
    else:
        wait_s = max(1, int(wait_submit_seconds))
        call_timeout = max(COORDINATOR_RECEIPT_CALL_TIMEOUT, wait_s + 5.0)

    def call(*argv, timeout):
        if callable(call_orca):
            return call_orca(*argv, timeout=timeout)
        return _local_call(native, *argv, timeout=timeout)

    try:
        sent_reply = call(
            'terminal', 'send', '--terminal', handle,
            '--text', prompt_text, '--enter', '--wait-submit', str(wait_s),
            timeout=call_timeout,
        )
    except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired) as exc:
        return False, f'prompt_send_{type(exc).__name__}'
    send_row = sent_reply.get('send') if isinstance(sent_reply, dict) else None
    return _prompt_turn_started(send_row, expected_handle=handle)


def _capture_and_persist_codex_coordinator_session(worktree, binding, route, receipt, *,
                                                   native=None, deadline=None, objective=None, run=None):
    """Return the launch receipt with the session a new Codex coordinator shows on its footer, saved on it as well.

    Codex names a session only once it runs. Without a complete footer for exactly this route the receipt stays as it
    is, and a later recovery needs live or sealed evidence."""
    from om_roles_thin import codex_footer, complete_display_screen

    left = COORDINATOR_RECEIPT_CALL_TIMEOUT if deadline is None else deadline - time.monotonic()
    if not isinstance(receipt, dict) or route['agent'] != 'codex' or receipt.get('provider_session') or left <= 0:
        return receipt
    try:
        frame = _local_call(native, 'terminal', 'read', '--terminal', binding['handle'], '--screen', '--limit', '2000',
                            timeout=min(COORDINATOR_RECEIPT_CALL_TIMEOUT, left)).get('terminal')
        if not complete_display_screen(frame, binding['handle'], allow_draft=True):
            return receipt
        shown, session = codex_footer(frame['tail'][-100:])
    except (OSError, ValueError, KeyError, TypeError, AttributeError, Refused, subprocess.TimeoutExpired):
        return receipt
    if shown != route or not session:
        return receipt
    return update_coordinator_launch_metadata(
        worktree, binding, provider_session=session, objective=objective, run=run, expected_nonce=receipt.get('nonce'),
    ) or receipt


def _ensure_coordinator_lead_parent(worktree, project, *, native=None):
    """Verify or repair the Orca parent of a direct coordinator checkout."""
    from om_orca_names import _verified_local_child
    from om_roles_thin import placement

    lead_path = placement('lead', project)['worktree']

    def read(path):
        result = _local_call(native, 'worktree', 'show', '--worktree', 'path:' + str(path),
                             timeout=COORDINATOR_RECEIPT_CALL_TIMEOUT)
        _verified_local_child(path, result)
        return result['worktree']

    try:
        parent = read(lead_path)
    except (OSError, ValueError, Refused, subprocess.TimeoutExpired):
        raise Refused('coordinator_launch_unproved',
                      detail=f'Could not verify the project lead worktree at {lead_path}.') from None
    try:
        child = read(worktree)
        if child.get('parentWorktreeId') == parent['id']:
            return
        _local_call(native, 'worktree', 'set', '--worktree', 'id:' + child['id'],
                    '--parent-worktree', 'id:' + parent['id'], timeout=COORDINATOR_RECEIPT_CALL_TIMEOUT)
        checked = read(worktree)
        if checked['id'] != child['id'] or checked.get('parentWorktreeId') != parent['id']:
            raise ValueError('Orca did not confirm the new parent.')
    except (OSError, ValueError, Refused, subprocess.TimeoutExpired):
        raise Refused('coordinator_launch_unproved',
                      detail=f'Could not verify the Orca parent of {worktree}.') from None
    print(f'Orca parent set to {lead_path}.', file=sys.stderr)


def _blocked_coordinator_start(launched, reason, project, issue, lead_run, native):
    """Hold the pane before any key or job, even if the lead wake cannot be confirmed."""
    from om_admin_fam_pod import send_to_run
    from om_redact import sanitize
    from om_roles_thin import placement

    pane = launched['terminal']
    handle = pane['handle']
    reason = ' '.join(sanitize(reason)[0].split())[:240]
    body = (f"{launched['route']['agent']} stopped at a dialog in {launched['title']} "
            f"({handle}, {pane['tabId']}) for {project} issue {issue}. Reason: {reason}. "
            "Ask the owner to inspect and answer the dialog in that tab. Leave it open and do not type into it.")
    sent = False
    try:
        if lead_run is None:
            # A direct CLI start need not have come from the repository lead.
            parent = placement('lead', project)
            lead, = (row for row in _read_standing_roles(project)
                     if row.get('role') == 'lead' and row.get('project') == project
                     and row.get('worktree') == parent['worktree'] and row.get('state') == 'running')
            if not isinstance(lead.get('terminal'), str) or not HANDLE.fullmatch(lead['terminal']):
                raise ValueError('Lead terminal unavailable.')
            binding = _read_target_analyst_run(native, lead['terminal'])
            lead_run = binding[0] if binding else None
        if _valid_coordinator_run(lead_run):
            message = send_to_run(_LocalOrcaAdapter(), lead_run, 'Coordinator start blocked', body,
                                  wake=True, require_message_receipt=True, timeout=10)
            sent = message['state'] == 'verified' and bool(message.get('message'))
    except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
        pass
    return dict(launched, ok=False, confirmed=False, prompt_attempted=False, prompt_sent=False,
                code='coordinator_start_unconfirmed', wait_reason=reason, reason=reason,
                issue=issue, lead_run=lead_run, lead_notified=sent,
                detail=body + (' Lead notified.' if sent else ' Lead mail unconfirmed. Notify the lead manually.'))


def start_guarded_coordinator(worktree, route, *, issue_number, lead_run=None, target='main',
                              wait_ms=COORDINATOR_RESUME_WAIT_MS, send_prompt=True, native=None, prepare_only=False,
                              skips=(), exception_card=None, lock_held=False, seen=()):
    """Start a fresh coordinator on a permanent fallback-chain route in `worktree`, verify live receipt, and deliver `Deliver #N` bound to `--issue`."""
    from om_roles_thin import agent_executable, coordinator_route_tier, is_named_standard_sol

    wt = _normalize_coordinator_worktree(os.fspath(worktree) if isinstance(worktree, os.PathLike) else worktree)
    if wt is None:
        raise Refused('coordinator_launch_unproved', detail='Invalid coordinator worktree path.')
    reserved_detail = reserved_role_worktree_reason(wt, check_git=True)
    if reserved_detail is not None:
        raise Refused('reserved_role_worktree', detail=reserved_detail)
    if type(issue_number) is not int or not (1 <= issue_number <= 9_999_999):
        raise Refused('coordinator_launch_unproved', detail='Invalid issue number.')
    named_sol_standard = is_named_standard_sol(route)
    if not valid_coordinator_route(route) or (coordinator_route_tier(route) is None and not named_sol_standard):
        raise Refused(
            'coordinator_launch_unproved',
            detail='Guarded start requires a step of the permanent coordinator fallback chain.',
        )
    try:
        project, _ = direct_worktree(wt)
    except (ValueError, KeyError, TypeError):
        raise Refused('coordinator_launch_unproved', detail='Worktree is not a registered task worktree.') from None
    if not _is_registered_repo(project):
        raise Refused('coordinator_launch_unproved', detail='Repository is not registered.')

    with contextlib.nullcontext() if lock_held else _coordinator_worktree_lock(wt):
        if not lock_held:
            existing_run_id = _worktree_open_objective_run(wt)
            existing_panes = _worktree_coordinator_panes(wt, native=native, run_id=existing_run_id)
            if existing_panes or existing_run_id:
                raise Refused('coordinator_active', detail='Use coordinator resume for this worktree.')
        executable = agent_executable(route['agent'])
        objective_id = f'issue-{issue_number}'
        launched = _launch_coordinator_pane(
            wt, dict(route), executable=executable, exception_card=exception_card,
            step_tier='standard' if named_sol_standard else None,
            objective=objective_id, lead_run=lead_run, native=native, seen=seen if prepare_only else None,
        )
        new_binding = launched['terminal']
        new_handle = new_binding['handle']
        wait_budget_ms = max(0, int(wait_ms)) if wait_ms is not None else COORDINATOR_RESUME_WAIT_MS
        confirm_deadline = time.monotonic() + (
            max(COORDINATOR_RECEIPT_TIMEOUT, wait_budget_ms / 1000.0 + COORDINATOR_RECEIPT_TIMEOUT)
            if wait_budget_ms > 0 else COORDINATOR_RECEIPT_TIMEOUT
        )
        wait_satisfied = False
        wait_reason = None
        blocked = None
        if wait_budget_ms > 0:
            wait_call_timeout = min(
                max(COORDINATOR_RECEIPT_CALL_TIMEOUT, wait_budget_ms / 1000.0 + 5.0),
                max(0.001, confirm_deadline - time.monotonic()),
            )
            try:
                waited = _local_call(
                    native, 'terminal', 'wait', '--terminal', new_handle, '--for', 'tui-idle',
                    '--timeout-ms', str(wait_budget_ms),
                    timeout=wait_call_timeout,
                )
                wait_row = waited.get('wait') if isinstance(waited, dict) else None
                blocked = wait_row.get('blockedReason') if isinstance(wait_row, dict) else None
                wait_satisfied = isinstance(wait_row, dict) and wait_row.get('satisfied') is True and not blocked
                if not wait_satisfied:
                    wait_reason = str(blocked or 'tui_idle_not_reached')
            except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired) as exc:
                wait_reason = f'tui_wait_{type(exc).__name__}'

        if blocked:
            return _blocked_coordinator_start(launched, wait_reason, project, issue_number, lead_run, native)
        recover_error = None
        if wait_reason == 'tui_idle_not_reached' and route['agent'] in ('antigravity', 'agy'):
            recover_deadline = max(confirm_deadline, time.monotonic() + COORDINATOR_RECEIPT_TIMEOUT)
            recovered, recover_err, blocked = _recover_agy_startup_tui_idle(
                new_handle, native=native, deadline=recover_deadline, wait_budget_ms=wait_budget_ms,
            )
            if blocked:
                return _blocked_coordinator_start(launched, recover_err, project, issue_number, lead_run, native)
            if recovered:
                wait_satisfied = True
                wait_reason = None
            elif recover_err is not None:
                recover_error = recover_err
                wait_reason = recover_err

        if prepare_only:
            # The confined owner unit cannot see the new provider's host PID.
            # Watch performs the same receipt proof before a separate submission.
            return {**launched, 'ok': wait_satisfied, 'code': wait_reason}

        receipt_deadline = max(confirm_deadline, time.monotonic() + COORDINATOR_RECEIPT_TIMEOUT)
        verified_receipt, receipt_error = _verify_coordinator_replacement(
            wt, new_binding, dict(route), native=native, deadline=receipt_deadline,
            **({'exception_card': exception_card} if exception_card else {}),
        )
        verified_receipt = _capture_and_persist_codex_coordinator_session(
            wt, new_binding, dict(route), verified_receipt,
            native=native, deadline=receipt_deadline, objective=objective_id,
        )
        if verified_receipt is None:
            reason_parts = [p for p in (receipt_error, wait_reason) if p]
            detail = (
                f'Started coordinator pane {new_handle} did not publish a verified live receipt '
                f'({", ".join(reason_parts) or "unverified"}); retained pane without sending Deliver #{issue_number}.'
            )
            return {
                **launched,
                'ok': False,
                'confirmed': False,
                'receipt_verified': False,
                'prompt_sent': False,
                'prompt_attempted': False,
                'action': 'start_unconfirmed',
                'code': 'coordinator_start_unconfirmed',
                'reason': receipt_error or 'receipt_missing',
                'wait_reason': wait_reason,
                'detail': detail,
                'issue': issue_number,
                'goal': f'Deliver #{issue_number}',
                'lead_run': lead_run,
            }

        prompt_text = _coordinator_start_prompt(issue_number, route, lead_run=lead_run, target=target, skips=skips)
        prompt_sent = False
        prompt_error = recover_error if not wait_satisfied else None
        if send_prompt and wait_satisfied:
            prompt_deadline = max(receipt_deadline, time.monotonic() + COORDINATOR_PROMPT_SUBMIT_TIMEOUT)
            prompt_sent, prompt_error = _send_coordinator_prompt(
                new_handle, prompt_text, agent=route['agent'], native=native, deadline=prompt_deadline,
            )

        if send_prompt and not prompt_sent:
            reason_note = prompt_error or wait_reason
            prompt_attempted = bool(wait_satisfied and prompt_error not in COORDINATOR_PRE_SUBMISSION_PROMPT_ERRORS)
            fail_code = (
                prompt_error if prompt_error in COORDINATOR_PROMPT_DISTINCT_CODES
                else 'coordinator_prompt_unconfirmed'
            )
            detail = (
                f'Started coordinator pane {new_handle} published a verified live receipt, '
                f'but delivering Deliver #{issue_number} was not confirmed'
                + (f' ({reason_note})' if reason_note else '')
                + '; retained pane for diagnosis.'
            )
            return {
                **launched,
                'ok': False,
                'confirmed': True,
                'receipt_verified': True,
                'prompt_sent': False,
                'prompt_attempted': prompt_attempted,
                'action': 'prompt_not_taken' if fail_code == 'prompt_not_taken' else 'prompt_unconfirmed',
                'code': fail_code,
                'reason': prompt_error or wait_reason or 'prompt_unconfirmed',
                'wait_reason': wait_reason,
                'detail': detail,
                'issue': issue_number,
                'goal': f'Deliver #{issue_number}',
                'lead_run': lead_run,
                'prompt': prompt_text,
            }

        return {
            **launched,
            'ok': True,
            'confirmed': True,
            'receipt_verified': True,
            'prompt_sent': prompt_sent,
            'prompt_attempted': bool(send_prompt and wait_satisfied),
            'action': 'started',
            'issue': issue_number,
            'goal': f'Deliver #{issue_number}',
            'lead_run': lead_run,
            'prompt': prompt_text,
        }


def prepare_watch_restart_pane(worktree, route, *, objective, run_id=None,
                               reserved_tier=None, wait_ms=COORDINATOR_RESUME_WAIT_MS, native=None, seen=()):
    """Owner-unit half of Watch dead-coordinator restart: verify no live pane under lock, launch permanent-chain pane, wait for tui-idle."""
    from om_roles_thin import agent_executable, coordinator_route_tier, is_named_standard_sol

    wt = _normalize_coordinator_worktree(os.fspath(worktree) if isinstance(worktree, os.PathLike) else worktree)
    if wt is None:
        raise Refused('coordinator_launch_unproved', detail='Invalid coordinator worktree path.')
    reserved_detail = reserved_role_worktree_reason(wt, check_git=True)
    if reserved_detail is not None:
        raise Refused('reserved_role_worktree', detail=reserved_detail)
    if not isinstance(objective, str) or not objective.strip():
        raise Refused('coordinator_objective_missing', detail='Missing objective id for Watch restart.')
    effective_reserved = (
        reserved_tier if reserved_tier in ('standard', 'complex') else _route_reserved_tier(route)
    )
    route_tier = coordinator_route_tier(route)
    if not valid_coordinator_route(route):
        raise Refused(
            'coordinator_launch_unproved',
            detail='Watch restart requires a valid coordinator route.',
        )
    named_sol_standard = is_named_standard_sol(route) and effective_reserved in (None, 'standard')
    if route_tier is None and not named_sol_standard:
        stored_prev = _latest_stored_coordinator_receipt_route(wt)
        approved_kept = (
            effective_reserved in ('standard', 'complex')
            and stored_prev is not None
            and dict(stored_prev) == dict(route)
            and _route_approved_out_of_chain(stored_prev)
            and _route_reserved_tier(stored_prev) == effective_reserved
        )
        if not approved_kept:
            raise Refused(
                'coordinator_launch_unproved',
                detail='Watch restart requires a step of the permanent coordinator fallback chain or a previously approved out-of-chain receipt.',
            )
    launch_reserved = (
        effective_reserved
        if effective_reserved in ('standard', 'complex') and effective_reserved != route_tier
        else None
    )
    try:
        project, _ = direct_worktree(wt)
    except (ValueError, KeyError, TypeError):
        raise Refused('coordinator_launch_unproved', detail='Worktree is not a registered task worktree.') from None
    if not _is_registered_repo(project):
        raise Refused('coordinator_launch_unproved', detail='Repository is not registered.')

    with _coordinator_worktree_lock(wt):
        existing_run_id = run_id if isinstance(run_id, str) and run_id.strip() else _worktree_open_objective_run(wt)
        run_holder = _run_coordinator_holder(existing_run_id, native=native)
        existing_panes = _worktree_coordinator_panes(wt, native=native, run_id=existing_run_id, run_holder=run_holder)
        if existing_panes:
            handles = ', '.join(p['terminal']['handle'] for p in existing_panes)
            raise Refused(
                'coordinator_active',
                detail=f'Coordinator pane already open in {wt} ({handles}); refusing Watch restart.',
            )
        executable = agent_executable(route['agent'])
        launched = _launch_coordinator_pane(
            wt, dict(route), executable=executable, exception_card=None,
            reserved_tier=launch_reserved, step_tier='standard' if named_sol_standard else None,
            objective=objective, run=run_id, native=native,
            lead_run=recorded_lead_run(wt, run_holder, objective_id=objective, run_id=existing_run_id), seen=seen,
        )
        new_binding = launched['terminal']
        new_handle = new_binding['handle']
        wait_budget_ms = max(0, int(wait_ms)) if wait_ms is not None else COORDINATOR_RESUME_WAIT_MS
        confirm_deadline = time.monotonic() + (
            max(COORDINATOR_RECEIPT_TIMEOUT, wait_budget_ms / 1000.0 + COORDINATOR_RECEIPT_TIMEOUT)
            if wait_budget_ms > 0 else COORDINATOR_RECEIPT_TIMEOUT
        )
        wait_satisfied = False
        wait_reason = None
        if wait_budget_ms > 0:
            wait_call_timeout = min(
                max(COORDINATOR_RECEIPT_CALL_TIMEOUT, wait_budget_ms / 1000.0 + 5.0),
                max(0.001, confirm_deadline - time.monotonic()),
            )
            try:
                waited = _local_call(
                    native, 'terminal', 'wait', '--terminal', new_handle, '--for', 'tui-idle',
                    '--timeout-ms', str(wait_budget_ms),
                    timeout=wait_call_timeout,
                )
                wait_row = waited.get('wait') if isinstance(waited, dict) else None
                if isinstance(wait_row, dict) and wait_row.get('satisfied') is True and not wait_row.get('blockedReason'):
                    wait_satisfied = True
                else:
                    wait_reason = (
                        str(wait_row.get('blockedReason'))
                        if isinstance(wait_row, dict) and wait_row.get('blockedReason')
                        else 'tui_idle_not_reached'
                    )
            except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired) as exc:
                wait_reason = f'tui_wait_{type(exc).__name__}'

        return {**launched, 'ok': wait_satisfied, 'code': wait_reason}


def _parse_coordinator_route_arg(route):
    """Parse canonical `AGENT/MODEL/EFFORT` string (or dict) into a validated coordinator route dict."""
    from om_pod_reads import LABEL

    if isinstance(route, dict):
        parsed = dict(route)
    elif isinstance(route, str):
        text = route.strip()
        if not LABEL.fullmatch(text):
            raise Refused('coordinator_route_invalid', detail='Expected canonical AGENT/MODEL/EFFORT route.')
        agent, model, effort = text.split('/', 2)
        parsed = {'agent': agent, 'model': model, 'effort': effort}
    else:
        raise Refused('coordinator_route_invalid', detail='Expected canonical AGENT/MODEL/EFFORT route.')
    if not valid_coordinator_route(parsed):
        raise Refused(
            'coordinator_route_invalid',
            detail=f"Unsupported or excluded coordinator route: {parsed.get('agent')}/{parsed.get('model')}/{parsed.get('effort')}.",
        )
    return parsed


def _read_pod_config_raw(*, pod_config_reader=None):
    """Read raw `pod config --json` once for route enablement and hold verification."""
    import om_core as c

    if callable(pod_config_reader):
        try:
            return pod_config_reader()
        except (OSError, ValueError, Refused, subprocess.TimeoutExpired):
            return None
    try:
        return _run_pod(['config', '--json'], cwd=str(c.HOME), timeout=10.0)
    except (OSError, ValueError, Refused, subprocess.TimeoutExpired):
        return None


def _verify_pod_route_enabled(route, *, pod_config_reader=None, raw_config=_UNSET):
    """Fail closed unless `route` is present in Pod's enabled routes (`pod config --json`)."""
    import om_pod_reads as pod_reads

    raw = _read_pod_config_raw(pod_config_reader=pod_config_reader) if raw_config is _UNSET else raw_config
    parsed = pod_reads.routes(raw)
    if parsed is None:
        raise Refused(
            'coordinator_route_disabled',
            detail='Could not verify enabled routes from `pod config --json`.',
        )
    label = f"{route['agent']}/{route['model']}/{route['effort']}"
    if not parsed.has(route['agent'], route['model'], route['effort']):
        raise Refused(
            'coordinator_route_disabled',
            detail=f'Route {label} is not enabled in Pod config/registry.',
        )
    return parsed


def _verify_explicit_route_eligible(route, *, raw_pod_config, now=None, quota_reader=None, claude_reader=None):
    """Enforce Pod pause/drain holds and quota/credits for `--route`."""
    import om_quota_handoff as qh

    now_val = None if now is None else float(now)
    holds = (
        raw_pod_config
        if (isinstance(raw_pod_config, dict) and 'paused_agents' in raw_pod_config
            and 'soft_drained_agents' in raw_pod_config and 'ok' in raw_pod_config)
        else qh.parse_pod_config_holds(raw_pod_config, now=now_val)
    )
    if not isinstance(holds, dict) or holds.get('ok') is not True:
        code = str(holds.get('code') or 'unreadable') if isinstance(holds, dict) else 'unreadable'
        raise Refused('pod_config_' + code, detail='Could not verify Pod pause/drain holds.')

    quota = _read_coordinator_quota(
        quota_reader=quota_reader, now=now_val, refresh_expired_codex=(route.get('agent') == 'codex'),
    )
    quota_now = time.time() if now_val is None else now_val
    if callable(claude_reader):
        claude_reading = claude_reader()
    elif qh._claude_weekly_from_sources(None, quota, quota_now).get('stage') == 'unknown':
        claude_reading = _read_coordinator_claude_usage()
    else:
        claude_reading = None
    decision_now = time.time() if now_val is None else now_val
    claude_info = qh._claude_weekly_from_sources(claude_reading, quota, decision_now)
    claude_rem = claude_info.get('remaining_percent')
    if not isinstance(quota, dict) or quota.get('ok') is not True:
        raise Refused('coordinator_quota_unreadable')

    step = qh.assess_coordinator_step(
        route,
        holds=holds,
        quota_snapshot=quota,
        claude_reading=claude_reading,
        now=decision_now,
    )
    refresh_failure = quota.get('codex_refresh_failure') if isinstance(quota, dict) else None
    if refresh_failure and route.get('agent') == 'codex':
        step['reasons'].append(f'codex_quota_refresh_failed:{refresh_failure}')
    if not step.get('eligible'):
        raise Refused('coordinator_no_eligible_route', detail=_format_selection_skips([step]) or None)
    return step, claude_rem


def _verify_repository_lead_caller(project, *, native=None, lead_verifier=None):
    """Verify the caller is the live standing lead of `project` and return its Orca Run ID."""
    import om_pod_reads as pod_reads
    from om_start_ready import StartReadyEnv, StartReadyRefused, _verify_dev_os_lead

    if callable(lead_verifier):
        try:
            lead_run = lead_verifier(project)
        except Refused:
            raise
        except StartReadyRefused as exc:
            raise Refused('lead_authority_required', detail=exc.message) from None
        except Exception:
            raise Refused(
                'lead_authority_required',
                detail=f'Only the verified live {project} lead may switch a coordinator route.',
            ) from None
        if not isinstance(lead_run, str) or not pod_reads.RUN.fullmatch(lead_run):
            raise Refused(
                'lead_authority_required',
                detail=f'Only the verified live {project} lead may switch a coordinator route.',
            )
        return lead_run

    def _run_cmd(argv, timeout=15):
        if native is not None and argv[:3] == ['orca', 'orchestration', 'run-current']:
            res = _local_call(native, 'orchestration', 'run-current', '--full', timeout=timeout)
            return 0, json.dumps({'ok': True, 'result': res}), ''
        return StartReadyEnv().exec(argv, timeout=timeout)

    try:
        return _verify_dev_os_lead(
            StartReadyEnv(project=project, run_cmd=_run_cmd if native is not None else None),
        )
    except StartReadyRefused as exc:
        raise Refused(
            'lead_authority_required',
            detail=f'Only the verified live {project} lead may switch a coordinator route ({exc.code}).',
        ) from None


def _text_mentions_route(text, route):
    """Return True when `text` names `route` (canonical agent/model/effort, model+effort, or short-model+effort)."""
    from om_orca_names import short_effort, short_model

    if not isinstance(text, str) or not text.strip() or not isinstance(route, dict):
        return False
    agent = str(route.get('agent') or '').lower()
    model = str(route.get('model') or '').lower()
    effort = str(route.get('effort') or '').lower()
    if not (agent and model and effort):
        return False
    low = text.lower()
    eff_variants = sorted({effort, short_effort(effort).lower()}, key=len, reverse=True)
    eff_pat = '(?:' + '|'.join(re.escape(e) for e in eff_variants) + ')'
    canonical = f'{agent}/{model}/{effort}'
    if re.search(rf'(?<![a-z0-9._/-]){re.escape(canonical)}{_ROUTE_TOKEN_END}', low):
        return True
    s_model = short_model(model).lower()
    # Keep direct Claude vs Antigravity Claude pools unambiguous.
    if agent == 'antigravity' and model.startswith('claude-'):
        if re.search(rf'(?<![a-z0-9._/-])(?:antigravity|agy)[\s:/-]+(?:{re.escape(model)}|{re.escape(s_model)})[\s:/-]+{eff_pat}{_ROUTE_TOKEN_END}', low):
            return True
        return False
    if agent == 'claude':
        if re.search(rf'(?<![a-z0-9._/-])(?:antigravity|agy)[\s:/-]+(?:{re.escape(model)}|{re.escape(s_model)})[\s:/-]+{eff_pat}{_ROUTE_TOKEN_END}', low):
            return False
    model_variants = sorted({model, s_model}, key=len, reverse=True)
    mod_pat = '(?:' + '|'.join(re.escape(m) for m in model_variants if m) + ')'
    expected_agents = {agent} | ({'agy'} if agent == 'antigravity' else set())
    for match in re.finditer(
        rf'(?<![a-z0-9._/-])(?:(antigravity|agy|codex|claude)[\s:/-]+)?{mod_pat}[\s:/-]+{eff_pat}{_ROUTE_TOKEN_END}',
        low,
    ):
        matched_agent = match.group(1)
        if matched_agent is None or matched_agent in expected_agents:
            return True
    return False


_ANY_ROUTE_TOKEN_RE = re.compile(
    r'(?<![a-z0-9._/-])(?:'
    r'(?:antigravity|codex|claude)/[a-z0-9][a-z0-9._-]*/(?:low|med|medium|high|xhigh|max)'
    r'|(?:(?:antigravity|agy|codex|claude)[\s:/-]+)?(?:neon|sol|astra|opus|sonnet|fable|terra|helium|hydrogen|haiku|luna|'
    r'gemini-[0-9a-z._-]+|gpt-[0-9a-z._-]+|claude-[0-9a-z._-]+)[\s:/-]+(?:low|med|medium|high|xhigh|max)'
    r')' + _ROUTE_TOKEN_END,
    re.I,
)


_ROUTE_ALIAS_RE = re.compile(r'(?<![a-z0-9._/-])agy-(opus|sonnet|gemini)(?![a-z0-9_/-]|\s+(?:low|med|medium|high|xhigh|max)\b)', re.I)


def _resolve_route_alias(text, route):
    """Write out `agy-opus`, `agy-sonnet` or `agy-gemini` as `route` when it names that route's pool and model."""
    if not isinstance(text, str) or not isinstance(route, dict) or route.get('agent') != 'antigravity':
        return text
    label = f"{route['agent']}/{route['model']}/{route['effort']}"
    return _ROUTE_ALIAS_RE.sub(
        lambda match: label if match.group(1).lower() in str(route['model']).lower().split('-') else match.group(0), text)


def _decision_clause(decision, route):
    """The card's route sentence without its closing period and a bracketed alias of `route`.

    An explanation stays in and makes the card refuse: no word check can prove free text harmless."""
    clause = decision.rstrip('.')
    alias = re.search(r'\s*\((agy-[a-z]+)\)\Z', clause, re.I)
    if alias is not None and _resolve_route_alias(alias.group(1), route) != alias.group(1):
        clause = clause[:alias.start()]
    return clause


def _answer_mentions_other_route(answer, route):
    """Return True if `answer` explicitly names a route token that does NOT match `route`."""
    if not isinstance(answer, str) or not answer.strip() or not isinstance(route, dict):
        return False
    tokens = [m.group(0) for m in _ANY_ROUTE_TOKEN_RE.finditer(answer)]
    if not tokens:
        return False
    return any(not _text_mentions_route(tok, route) for tok in tokens)


def _text_mentions_destination(text, route, *, allow_multiple=False):
    """Return True when `text` unambiguously names `route` as a positive destination (not a `from`/`off`/`away from` source)."""
    if not isinstance(text, str) or not text.strip() or not isinstance(route, dict):
        return False
    from_to = _FROM_TO_CLAUSE_RE.search(text)
    if from_to is not None:
        dest = from_to.group(2)
    else:
        dest = text
    matched_any = False
    for match in _ANY_ROUTE_TOKEN_RE.finditer(dest):
        tok = match.group(0)
        if not _text_mentions_route(tok, route):
            if not allow_multiple:
                return False
            continue
        prefix = dest[:match.start()]
        if _NEGATIVE_ROUTE_PREFIX_RE.search(prefix) is not None:
            return False
        matched_any = True
    if not matched_any:
        return False
    if not allow_multiple and _answer_mentions_other_route(dest, route):
        return False
    return True


def _is_clean_route_selection(answer, route, *, options=None, worktree=None, objective=None):
    """Return True when `answer` is purely an exact destination route pick or a verified option matching `route`."""
    if not isinstance(answer, str) or not answer.strip() or not isinstance(route, dict):
        return False
    trimmed = ' '.join(answer.strip().split()).rstrip('.! ').strip()
    if not trimmed:
        return False
    if _text_has_conflicting_route_fragment(trimmed, route, allow_from_source=False):
        return False
    opt_prefix = re.match(r'^(?:option\s+)?([1-9]|[a-z])[.):-]\s*(.+)$', trimmed, re.I)
    if opt_prefix is not None:
        if not isinstance(options, (list, tuple)) or not options:
            return False
        tag, rest = opt_prefix.group(1), opt_prefix.group(2).strip()
        idx = int(tag) - 1 if tag.isdigit() else ord(tag.lower()) - ord('a')
        if not (0 <= idx < len(options)) or not isinstance(options[idx], str):
            return False
        opt_text = ' '.join(options[idx].strip().split())
        opt_own_prefix = re.match(r'^(?:option\s+)?([1-9]|[a-z])[.):-]\s*(.+)$', opt_text, re.I)
        if opt_own_prefix is not None:
            if opt_own_prefix.group(1).lower() != tag.lower():
                return False
            opt_body = opt_own_prefix.group(2).strip()
        else:
            opt_body = opt_text
        if (_OWNER_REFUSAL_RE.search(opt_body) is not None
                or _OWNER_CONDITIONAL_RE.search(opt_body) is not None
                or _OTHER_ROLE_RE.search(opt_body) is not None
                or _LEAD_TARGET_RE.search(opt_body) is not None
                or '?' in opt_body
                or not _text_mentions_destination(opt_body, route)
                or _text_has_conflicting_route_fragment(opt_body, route, allow_from_source=False)):
            return False
        if worktree is not None and not _is_valid_switch_answer(
            opt_body, route, worktree=worktree, objective=objective, options=None,
        ):
            return False
        candidate = rest
    else:
        candidate = trimmed
    candidate = re.sub(r'^(?:to|on|onto)\s+', '', candidate, flags=re.I).strip()
    match = _ANY_ROUTE_TOKEN_RE.fullmatch(candidate)
    return (
        match is not None
        and _text_mentions_route(match.group(0), route)
        and not _text_has_conflicting_route_fragment(match.group(0), route, allow_from_source=False)
    )


def _has_coordinator_switch_target(text):
    """Return True when `text` explicitly targets the coordinator (not as speaker or another role)."""
    if not isinstance(text, str) or not text.strip():
        return False
    if (_OTHER_ROLE_RE.search(text) is not None
            or _LEAD_TARGET_RE.search(text) is not None
            or _COORDINATOR_SPEAKER_RE.search(text) is not None):
        return False
    return _COORDINATOR_ROLE_RE.search(text) is not None and _COORDINATOR_TARGET_CLAUSE_RE.search(text) is not None


_CARD_WIRE_TAG_RE = re.compile(r'<[^>]*>')
_CARD_ALLOWED_EXACT_TAG_RE = re.compile(r'^</?(?:b|i|code)>$')
_NEUTRAL_SWITCH_LABEL_PAT = (
    rf'(?:route\s+switch|{_COORDINATOR_WORD_PAT}\s+route\s+switch|{_COORDINATOR_WORD_PAT}\s+switch|model\s+switch|switch)'
)
_ROUTE_PHRASE_PAT = (
    r'(?:(?:codex|claude|antigravity|agy)/[a-z0-9._-]+/(?:low|med|medium|high|xhigh|max)|'
    r'(?:(?:codex|claude|antigravity|agy)\s+)?'
    r'(?:astra|sol|neon|terra|opus|sonnet|helium|hydrogen|fable|gpt-[a-z0-9.-]+|gemini-[a-z0-9.-]+|claude-[a-z0-9.-]+)'
    r'\s+(?:low|med|medium|high|xhigh|max))'
)
_FROM_ROUTE_BEFORE_TO_RE = re.compile(
    rf'\bfrom\s+{_ROUTE_PHRASE_PAT}(?=\s+(?:to|on|onto)\b)',
    re.I,
)
_STANDALONE_AGENT_RE = re.compile(r'\b(codex|claude|antigravity|agy)\b', re.I)
_STANDALONE_MODEL_RE = re.compile(
    r'\b(astra|sol|neon|terra|opus|sonnet|helium|hydrogen|fable|haiku|luna|'
    r'gpt-[a-z0-9.-]+|gemini-[a-z0-9.-]+|claude-[a-z0-9.-]+)\b',
    re.I,
)
_STANDALONE_EFFORT_RE = re.compile(r'\b(low|med|medium|high|xhigh|max)\b', re.I)
_PURE_AFFIRMATIVE_ANSWER_RE = re.compile(
    r'^(?:yes|yep|yeah|ok|okay|approve|approved|confirm|confirmed|authorize|authorized|'
    r'go\s+ahead|proceed|agreed?|lgtm|do\s+it|allow(?:ed)?|grant(?:ed)?)(?:\s+now)?$',
    re.I,
)


def _render_card_visible_text(raw_question):
    """Render card text with om_owner_requests's exact visible HTML rules and fail closed on literal/attributed markup."""
    from om_owner_requests import Refused as OwnerReqRefused, render_owner_html

    if not isinstance(raw_question, str) or not raw_question.strip():
        return None
    try:
        wire, visible = render_owner_html(raw_question, allow_blockquote=False)
    except (OwnerReqRefused, ValueError, TypeError):
        return None
    # Any leftover '<', '>', or '&' in visible text means attributed/unrecognized tags or literal entities
    # that Telegram renders verbatim to the owner; fail closed.
    if '<' in visible or '>' in visible or '&' in visible:
        return None
    for tag_match in _CARD_WIRE_TAG_RE.finditer(wire):
        if _CARD_ALLOWED_EXACT_TAG_RE.fullmatch(tag_match.group(0)) is None:
            return None
    return visible


def _valid_card_subject_for_worktree(subject, worktree, *, objective=None):
    """Verify a card heading binds strictly to THIS worktree's project/task/objective/issue with bounded neutral labels only."""
    if not subject:
        return True
    if re.fullmatch(rf'(?:{_COORDINATOR_WORD_PAT}\s+)?route\s+switch', subject, re.I):
        return True
    try:
        scope_pat = _scope_clause_pattern(worktree, objective=objective)
    except (ValueError, KeyError, TypeError):
        return False
    pat = (
        rf'^(?:(?:{_COORDINATOR_WORD_PAT}\s+)?(?:route\s+switch|switch)\s*[:—–-]\s*)?'
        rf'{scope_pat}'
        rf'(?:\s+{_COORDINATOR_WORD_PAT}(?:\s+route\s+switch)?)?$'
    )
    return re.fullmatch(pat, subject, re.I) is not None


def _parse_card_question_structure(raw_question, *, worktree=None, objective=None):
    """Parse a plain or formatted Telegram card question into `(subject, decision)`, failing closed on extra/bad sections."""
    visible = _render_card_visible_text(raw_question)
    if not visible:
        return None
    paras = [' '.join(p.split()).strip() for p in re.split(r'\r?\n[ \t]*\r?\n', visible.strip()) if p.strip()]
    if len(paras) == 1:
        decision = paras[0]
        tldr = re.match(r'^tl;dr(?:[:\s—–·-]+)(.+)$', decision, re.I)
        if tldr is not None:
            decision = tldr.group(1).strip()
        return ('', decision) if decision else None
    if len(paras) == 2:
        subject, body = paras[0], paras[1]
        if ('?' in subject
                or _OWNER_REFUSAL_RE.search(subject) is not None
                or _QUESTION_CONDITIONAL_RE.search(subject) is not None
                or _OTHER_ROLE_RE.search(subject) is not None
                or _LEAD_TARGET_RE.search(subject) is not None):
            return None
        if worktree is not None and not _valid_card_subject_for_worktree(subject, worktree, objective=objective):
            return None
        tldr = re.match(r'^tl;dr(?:[:\s—–·-]+)(.+)$', body, re.I)
        if tldr is None:
            return None
        decision = tldr.group(1).strip()
        return (subject, decision) if decision else None
    return None


def _text_has_conflicting_route_fragment(text, route, *, allow_from_source=False):
    """Return True if `text` names any agent, model, effort, or canonical route contradicting `route`."""
    from om_pod_reads import LABEL

    if not isinstance(text, str) or not isinstance(route, dict):
        return False
    check_text = _FROM_ROUTE_BEFORE_TO_RE.sub('', text) if allow_from_source else text
    exp_agent = str(route.get('agent') or '').lower()
    exp_model = str(route.get('model') or '').lower()
    exp_effort = str(route.get('effort') or '').lower()
    expected_agents = {exp_agent} | ({'agy'} if exp_agent == 'antigravity' else set())
    expected_efforts = {exp_effort} | ({'med'} if exp_effort == 'medium' else set())
    expected_models = {exp_model}
    for alias in ('astra', 'sol', 'neon', 'terra', 'opus', 'sonnet', 'helium', 'hydrogen', 'fable', 'haiku', 'luna'):
        if alias in exp_model:
            expected_models.add(alias)
    canonical = f'{exp_agent}/{exp_model}/{exp_effort}'
    # First check any canonical AGENT/MODEL/EFFORT tokens and strip them so their inner segments don't double-match.
    stripped = check_text
    for tok in check_text.split():
        cleaned = tok.strip('.,!?;:"\'()[]')
        if LABEL.fullmatch(cleaned):
            if cleaned.lower() != canonical:
                return True
            stripped = stripped.replace(cleaned, ' ')
    for m in _STANDALONE_MODEL_RE.finditer(stripped):
        if m.group(1).lower() not in expected_models:
            return True
    # Strip matched expected model tokens (e.g. `claude-opus-5-5`) before checking standalone agent tokens
    # so non-canonical Antigravity Claude phrases like `antigravity claude-opus-5-5 high` do not false-fail.
    stripped_no_models = _STANDALONE_MODEL_RE.sub(' ', stripped)
    for m in _STANDALONE_EFFORT_RE.finditer(stripped_no_models):
        if m.group(1).lower() not in expected_efforts:
            return True
    for m in _STANDALONE_AGENT_RE.finditer(stripped_no_models):
        if m.group(1).lower() not in expected_agents:
            return True
    return False


def _scope_clause_pattern(worktree, objective=None):
    """Build a bounded regex matching only this worktree/task/objective/issue scope (with bounded neutral label only)."""
    from om_orca_names import task_issue_number

    project, task = direct_worktree(worktree)
    alts = {f'{project}/{task}', task}
    if isinstance(objective, str) and objective.strip():
        obj = objective.strip()
        alts.update({obj, f'{project}/{obj}'})
    for raw_slug in (task, objective):
        num = task_issue_number(raw_slug) if isinstance(raw_slug, str) and raw_slug else None
        if num is not None:
            alts.update({f'{project}#{num}', f'issue-{num}', f'#{num}'})
    escaped = '|'.join(re.escape(item) for item in sorted(alts, key=len, reverse=True))
    return (
        rf'(?:(?:standard|complex)\s+(?:tier\s+)?)?(?:{escaped})'
        rf'(?:\s*\({_NEUTRAL_SWITCH_LABEL_PAT}\))?'
    )


def _is_valid_switch_clause(text, route, *, worktree, objective=None, allow_multiple_routes=False):
    """Match one complete present-tense coordinator switch card clause with zero unparsed qualifiers."""
    if not isinstance(text, str) or not text.strip():
        return False
    try:
        scope_pat = _scope_clause_pattern(worktree, objective=objective)
    except (ValueError, KeyError, TypeError):
        return False
    norm = ' '.join(text.strip().split()).rstrip('?').strip()
    if not norm:
        return False
    prefix = r'(?:(?:should|can)\s+we\s+|(?:ok|okay)\s+to\s+|(?:approve|confirm)\s+)?'
    dest_route = (
        rf'(?P<dest1>{_ROUTE_PHRASE_PAT})(?:\s+or\s+(?P<dest2>{_ROUTE_PHRASE_PAT}))?'
        if allow_multiple_routes
        else rf'(?P<dest1>{_ROUTE_PHRASE_PAT})'
    )
    scoped_coordinator = rf'(?:{scope_pat}\s+)?{_COORDINATOR_WORD_PAT}'
    order1 = (
        r'(?:switch(?:ing)?|chang(?:e|ing)|mov(?:e|ing)|put(?:ting)?|set(?:ting)?|'
        r'rout(?:e|ing)|re-?rout(?:e|ing)|run(?:ning)?|launch(?:ing)?|resum(?:e|ing)|escalat(?:e|ing))\s+'
        rf'(?:(?:the|this)\s+)?{scoped_coordinator}'
        rf'(?:\s+(?:for|on)\s+{scope_pat})?'
        rf'(?:\s+from\s+{_ROUTE_PHRASE_PAT})?'
        rf'\s+(?:to|on|onto)\s+{dest_route}'
        rf'(?:\s+(?:for|on)\s+{scope_pat})?'
        r'(?:\s+now)?'
    )
    order2 = (
        rf'(?:use|using|run|running|launch|launching)\s+{dest_route}'
        rf'\s+(?:for|on)\s+(?:(?:the|this)\s+)?{scoped_coordinator}'
        rf'(?:\s+(?:for|on)\s+{scope_pat})?'
        r'(?:\s+now)?'
    )
    match = re.fullmatch(rf'{prefix}{order1}', norm, re.I)
    if match is None:
        match = re.fullmatch(rf'{prefix}{order2}', norm, re.I)
    if match is None:
        return False
    if route is not None:
        dest_phrases = [match.group('dest1')]
        dest2 = match.groupdict().get('dest2')
        if dest2:
            dest_phrases.append(dest2)
        if len(dest_phrases) == 1:
            if (not _text_mentions_route(dest_phrases[0], route)
                    or _text_has_conflicting_route_fragment(dest_phrases[0], route, allow_from_source=False)
                    or _text_has_conflicting_route_fragment(norm, route, allow_from_source=True)):
                return False
        else:
            # Multi-option question ("to X or Y"): at least one individually parsed alternative must match `route`
            # with zero agent/model/effort conflict, and nothing outside the parsed alternatives may conflict.
            matched_alt = any(
                _text_mentions_route(alt, route)
                and not _text_has_conflicting_route_fragment(alt, route, allow_from_source=False)
                for alt in dest_phrases
            )
            if not matched_alt:
                return False
            d1_start, d1_end = match.span('dest1')
            d2_start, d2_end = match.span('dest2')
            outside = norm[:d1_start] + ' ' + norm[d1_end:d2_start] + ' ' + norm[d2_end:]
            if _text_has_conflicting_route_fragment(outside, route, allow_from_source=True):
                return False
    return True


def _is_valid_switch_answer(answer, route, *, worktree, objective=None, options=None):
    """Match one complete unconditional affirmative answer or exact destination route pick with zero extra qualifiers."""
    if not isinstance(answer, str) or not answer.strip():
        return False
    norm = ' '.join(answer.strip().split()).rstrip('.!').strip()
    if not norm:
        return False
    if route is not None and _text_has_conflicting_route_fragment(norm, route, allow_from_source=False):
        return False
    if _PURE_AFFIRMATIVE_ANSWER_RE.fullmatch(norm) is not None:
        return True
    if route is not None and _is_clean_route_selection(
        answer, route, options=options, worktree=worktree, objective=objective,
    ):
        return True
    try:
        scope_pat = _scope_clause_pattern(worktree, objective=objective)
    except (ValueError, KeyError, TypeError):
        return False
    aff_route_re = re.compile(
        r'^(?:(?:yes|yep|yeah|ok|okay|approve|approved|confirm|confirmed|authorize|authorized|go\s+ahead|proceed|do\s+it)[,:\s]+)?'
        rf'(?:(?:switch(?:ing)?|move|put|set|use|run)\s+(?:(?:the\s+)?{_COORDINATOR_WORD_PAT}\s+)?(?:to|on|onto)?\s*)?'
        rf'{_ROUTE_PHRASE_PAT}'
        rf'(?:\s+(?:for|on)\s+{scope_pat})?'
        r'(?:\s+now)?$',
        re.I,
    )
    if aff_route_re.fullmatch(norm) is not None:
        return route is None or _text_mentions_destination(norm, route)
    return False


def _owner_words_target_other_issue(cleaned, worktree, *, objectives=(), seat_worktrees=()):
    """Return True when `--words` mentions issue number(s) that exclude this seat's job(s)."""
    from om_orca_names import task_issue_number

    try:
        _, task = direct_worktree(worktree)
    except (ValueError, KeyError, TypeError):
        return True
    slugs = [task, *objectives]
    for seat_wt in seat_worktrees:
        try:
            slugs.append(direct_worktree(seat_wt)[1])
        except (ValueError, KeyError, TypeError):
            pass
    allowed = {n for slug in slugs if isinstance(slug, str) and (n := task_issue_number(slug)) is not None}
    mentioned = {int(m.group(1)) for m in _ISSUE_REF_RE.finditer(cleaned)}
    return bool(mentioned and not (mentioned & allowed))


def _card_binds_to_worktree(req, worktree, *, objective=None, route=None, allow_multiple_routes=False):
    """Verify an owner.read request binds strictly by exact canonical reference (`project/<slug>`) and action."""
    if req.get('kind') is not None and req.get('kind') != 'question':
        return False
    try:
        project, task = direct_worktree(worktree)
    except (ValueError, KeyError, TypeError):
        return False

    thread = req.get('thread')
    if thread is not None:
        if not isinstance(thread, dict):
            return False
        t_proj = thread.get('project')
        if t_proj is not None and t_proj != project:
            return False
        t_task = thread.get('task')
        if t_task is not None and t_task != '':
            if not isinstance(t_task, str):
                return False
            if t_task not in ('lead', 'director') and t_task != task:
                return False

    reference = req.get('reference')
    raw_question = req.get('question')
    if not isinstance(reference, str) or not reference:
        return False
    allowed_refs = {f'{project}/{task}'}
    if isinstance(objective, str):
        obj = objective.strip()
        if obj and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}', obj):
            allowed_refs.add(f'{project}/{obj}')
    if reference not in allowed_refs:
        return False

    parsed = _parse_card_question_structure(raw_question, worktree=worktree, objective=objective)
    if parsed is None:
        return False
    subject, decision = parsed
    visible_question = f'{subject} {decision}'.strip() if subject else decision

    # Reject cards framed negatively (avoid/wait/away-from), conditionally, or targeting any non-coordinator role.
    if (_OWNER_REFUSAL_RE.search(visible_question) is not None
            or _QUESTION_CONDITIONAL_RE.search(visible_question) is not None
            or _OTHER_ROLE_RE.search(visible_question) is not None
            or _LEAD_TARGET_RE.search(visible_question) is not None):
        return False
    # Heading consistency is ALWAYS checked regardless of answer wording (never bypassed by allow_multiple_routes).
    if subject and route is not None and _text_has_conflicting_route_fragment(subject, route, allow_from_source=False):
        return False
    clause = _decision_clause(decision, route)
    if not _is_valid_switch_clause(
        clause, route, worktree=worktree, objective=objective,
        allow_multiple_routes=allow_multiple_routes,
    ):
        return False
    if not _has_coordinator_switch_target(clause) or _COORDINATOR_SWITCH_ACTION_RE.search(visible_question) is None:
        return False
    if _ROUTE_SWITCH_CUE_RE.search(visible_question) is None and not (route is not None and _text_mentions_route(visible_question, route)):
        return False
    return True


def _verify_owner_card(card, worktree, *, route=None, objective=None, owner_card_verifier=None):
    """Verify `--owner-card oq-...` is an answered, affirmative approval bound to this switch and target."""
    from om_owner_requests import IDENT, SOCKET
    from om_telegram_relay import exchange

    if not isinstance(card, str) or not IDENT.fullmatch(card):
        raise Refused(
            'coordinator_owner_evidence_invalid',
            detail='Invalid --owner-card ID; expected exact oq-<24 hex> format.',
        )

    def _reply_approved(reply):
        if reply is True:
            return True
        if not isinstance(reply, dict) or reply.get('ok') is not True:
            return False
        if reply.get('approved') is True and 'request' not in reply:
            return True
        req = reply.get('request')
        if not isinstance(req, dict) or req.get('id') != card:
            return False
        if req.get('state') not in ('answered', 'delivered', 'unknown'):
            return False
        # Fail closed when owner.read reports extra card parts (or omits has_parts).
        if req.get('has_parts') is not False or bool(req.get('parts')):
            return False
        answer = req.get('answer')
        if not isinstance(answer, str) or not answer.strip():
            return False
        if '?' in answer:
            return False
        norm_ans = ' '.join(answer.strip().lower().split())
        if (norm_ans in _OWNER_CARD_REJECT_ANSWERS
                or _OWNER_REFUSAL_RE.search(answer) is not None
                or _OWNER_CONDITIONAL_RE.search(answer) is not None):
            return False
        if (_OTHER_ROLE_RE.search(answer) is not None
                or _LEAD_TARGET_RE.search(answer) is not None
                or _COORDINATOR_SPEAKER_RE.search(answer) is not None):
            return False
        options = req.get('options') if isinstance(req.get('options'), list) else []
        # An alias names no effort, so it picks nothing out of a card that offers several routes.
        ans_names_route = route is not None and _text_mentions_destination(answer, route)
        answer = _resolve_route_alias(answer, route)
        ans_names_target = route is not None and _text_mentions_destination(answer, route)
        if not _is_valid_switch_answer(answer, route, worktree=worktree, objective=objective, options=options):
            return False
        if not _card_binds_to_worktree(
            req, worktree, objective=objective, route=route, allow_multiple_routes=ans_names_route,
        ):
            return False
        has_affirmative = _OWNER_AFFIRMATIVE_RE.search(answer) is not None
        clean_route_pick = ans_names_target and _is_clean_route_selection(
            answer, route, options=options, worktree=worktree, objective=objective,
        )
        if not has_affirmative and not clean_route_pick:
            return False
        if route is not None:
            if _ANY_ROUTE_TOKEN_RE.search(answer) is not None and not ans_names_target:
                return False
            parsed = _parse_card_question_structure(str(req.get('question') or ''), worktree=worktree, objective=objective)
            if parsed is None:
                return False
            clause = _decision_clause(parsed[1], route)
            if not _text_mentions_destination(clause, route, allow_multiple=ans_names_route):
                return False
            if not ans_names_target and options:
                # If multiple distinct routes appear across options, a generic answer must match the target option.
                other_option_routes = any(
                    isinstance(opt, str) and (
                        (_ANY_ROUTE_TOKEN_RE.search(opt) and not _text_mentions_route(opt, route))
                        or _text_has_conflicting_route_fragment(opt, route, allow_from_source=False)
                    )
                    for opt in options
                )
                if other_option_routes:
                    return False
        return True

    if callable(owner_card_verifier):
        try:
            ok = _reply_approved(owner_card_verifier(card, worktree))
        except Refused:
            raise
        except Exception:
            ok = False
        if not ok:
            raise Refused(
                'coordinator_owner_card_unverified',
                detail=f'Owner card {card} could not be verified as an affirmative approval bound to this switch.',
            )
        return card

    handle = os.environ.get('ORCA_TERMINAL_HANDLE')
    pane = os.environ.get('ORCA_PANE_KEY')
    if isinstance(handle, str) and handle and isinstance(pane, str) and pane:
        try:
            reply = exchange(
                SOCKET,
                {'v': 1, 'op': 'owner.read', 'id': card, 'sender': {'handle': handle, 'pane': pane}},
            )
            if _reply_approved(reply):
                return card
        except (OSError, ValueError, KeyError, TypeError):
            pass

    if route is None and _coordinator_exception_approved(card, worktree):
        return card

    raise Refused(
        'coordinator_owner_card_unverified',
        detail=f'Owner card {card} could not be verified as an affirmative approval bound to this switch.',
    )


def route_switch_card_check(reference, question, options, *, has_parts=False):
    """Which answers of a draft card would pass `resume --route --owner-card`, by the verifier itself.

    None when the draft names no coordinator route."""
    import om_core as c
    from om_roles_thin import COORDINATOR_ROUTES_BY_TIER

    visible = _render_card_visible_text(question) or question
    if re.search(r'\broute\s+switch\b', visible, re.I) is None and not (
            _COORDINATOR_ROLE_RE.search(visible) and (_ANY_ROUTE_TOKEN_RE.search(visible) or _ROUTE_ALIAS_RE.search(visible))):
        return None
    routes = [route for chain in COORDINATOR_ROUTES_BY_TIER.values() for route in chain if _text_mentions_route(visible, route)]
    for match in _ANY_ROUTE_TOKEN_RE.finditer(visible):
        try:
            routes.append(_parse_coordinator_route_arg(match.group(0).lower()))
        except Refused:
            continue
    card = 'oq-' + '0' * 24
    accepted = {}
    for route in routes:
        label = f"{route['agent']}/{route['model']}/{route['effort']}"
        for option in options:
            request = {'id': card, 'state': 'answered', 'has_parts': bool(has_parts), 'kind': 'question',
                       'reference': reference, 'question': question, 'options': list(options), 'answer': option}
            try:
                _verify_owner_card(card, c.HOME / 'worktrees' / reference, route=route,
                                   owner_card_verifier=lambda *_: {'ok': True, 'request': request})
            except Refused:
                continue
            if option not in accepted.setdefault(label, []):
                accepted[label].append(option)
    return accepted


def _coordinator_reserved_tier(prior_pane, prior_route, *, infer=True):
    """Determine the job's reserved coordinator tier from the prior receipt or route (legacy defaults to standard)."""
    from om_roles_thin import coordinator_route_tier

    if isinstance(prior_pane, dict):
        receipt = prior_pane.get('receipt')
        if isinstance(receipt, dict):
            if receipt.get('reserved_tier') in ('standard', 'complex'):
                return receipt['reserved_tier']
            rs = receipt.get('route_switch')
            if isinstance(rs, dict) and rs.get('reserved_tier') in ('standard', 'complex'):
                return rs['reserved_tier']
            if receipt.get('tier') in ('standard', 'complex'):
                return receipt['tier']
        if prior_pane.get('reserved_tier') in ('standard', 'complex'):
            return prior_pane['reserved_tier']
    route_tier = _route_reserved_tier(prior_route)
    if route_tier is not None:
        return route_tier
    if infer:
        return coordinator_route_tier(prior_route, recorded=True) or 'standard'
    return None


def _coordinator_resume_tier(prior_pane, prior_route, issue_tier):
    reserved = _route_reserved_tier(prior_route)
    if reserved is None and prior_pane is not None:
        if 'reserved_tier' in prior_pane:
            reserved = prior_pane['reserved_tier']
        else:
            reserved = _coordinator_reserved_tier(prior_pane, prior_route, infer=issue_tier is None)
    return coordinator_issue_resume_tier(reserved, issue_tier)


def coordinator_issue_resume_tier(reserved, issue_tier):
    if issue_tier == 'complex' and reserved == 'standard':
        raise Refused(
            'coordinator_tier_conflict',
            detail='This objective reserved Standard, and its issue now requires Complex '
                   '(Neon high -> Astra high -> Opus high). Resolve the tier conflict before resuming.',
        )
    return reserved or issue_tier


def _read_open_coordinator_run(run_id, *, native=None, timeout=COORDINATOR_RECEIPT_CALL_TIMEOUT):
    """Read and verify an open Orca Run with a valid coordinator_handle (fail closed)."""
    import om_pod_reads as pod_reads

    if not isinstance(run_id, str) or not pod_reads.RUN.fullmatch(run_id):
        raise Refused(
            'coordinator_active',
            detail='Lead route switch requires an identified open Run on the objective.',
        )
    try:
        run_reply = _local_call(native, 'orchestration', 'run-show', '--id', run_id, '--full', timeout=timeout)
    except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
        raise Refused(
            'coordinator_active',
            detail=f'Could not verify open Run {run_id} before route switch.',
        ) from None
    run_obj = run_reply.get('run') if isinstance(run_reply, dict) else None
    if not isinstance(run_obj, dict) or (run_obj.get('id') is not None and run_obj.get('id') != run_id):
        raise Refused(
            'coordinator_active',
            detail=f'Orca returned an unreadable Run {run_id} reply; refusing route switch.',
        )
    _refuse_standing_seat_run(run_id, run_obj)
    for key in ('state', 'status'):
        val = run_obj.get(key)
        if isinstance(val, str) and val.strip().lower() in _CLOSED_RUN_STATES:
            raise Refused(
                'coordinator_active',
                detail=f'Run {run_id} is not open (state={val}); refusing route switch.',
            )
    raw_holder = run_obj.get('coordinator_handle')
    if not isinstance(raw_holder, str) or not HANDLE.fullmatch(raw_holder):
        raise Refused(
            'coordinator_active',
            detail=f'Run {run_id} has no verified coordinator holder; refusing route switch.',
        )
    raw_pk = run_obj.get('coordinator_pane_key')
    pane_key = raw_pk.strip() if isinstance(raw_pk, str) and raw_pk.strip() else None
    return run_obj, raw_holder, pane_key


def _assignment_record_is_pending(rec):
    """Return True when a typed Pod assignment_records entry represents unsettled work."""
    if not isinstance(rec, dict):
        return True
    if rec.get('void') is True:
        return False
    events = rec.get('events')
    if isinstance(events, list):
        if rec.get('accepted') is False:
            return True
        if any(isinstance(ev, dict) and ev.get('kind') == 'accepted' for ev in events):
            return False
        return True
    if rec.get('accepted') is True:
        return False
    if rec.get('accepted') is False:
        return True
    st_val = str(rec.get('state') or rec.get('status') or '').strip().lower()
    return not st_val or st_val in _ACTIVE_WORK_STATES


def _work_item_label(item):
    """Name one pending work item for a refusal: its id and state (#1284)."""
    if not isinstance(item, dict):
        return f'item {str(item)[:60]!r}'
    ident = next(
        (item[key] for key in ('assignment', 'id', 'dispatchId', 'dispatch', 'taskId', 'task', 'handle', 'messageId')
         if isinstance(item.get(key), str) and item[key].strip()),
        'unnamed item',
    )
    state = item.get('state') or item.get('status')
    if not state and ('events' in item or 'accepted' in item):
        state = 'not accepted'
    return f'{str(ident)[:60]} (state {str(state)[:40] if state else "missing"})'


def _collection_has_active_work(items):
    """Return a label naming the first active item in a work collection, or None."""
    if not isinstance(items, list):
        return None
    for item in items:
        if isinstance(item, dict):
            if 'events' in item or 'void' in item or 'accepted' in item:
                if _assignment_record_is_pending(item):
                    return _work_item_label(item)
                continue
            st_val = str(item.get('state') or item.get('status') or '').strip().lower()
            if not st_val or st_val in _ACTIVE_WORK_STATES:
                return _work_item_label(item)
        elif item:
            return _work_item_label(item)
    return None


def _run_has_pending_work(run_obj):
    """Return what pending work the Orca Run shows (field, item and state), or None."""
    if not isinstance(run_obj, dict):
        return None
    for key in ('activeWorkers', 'active_workers', 'pendingTasks', 'pending_tasks',
                'pendingDispatches', 'pending_dispatches', 'unreadMessages', 'unread_messages',
                'unreadCount', 'unread_count', 'pendingQuestions', 'pending_questions'):
        val = run_obj.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            return f'Run field {key}={val}'
        if isinstance(val, list) and (label := _collection_has_active_work(val)):
            return f'Run field {key}: {label}'
    for key in ('workers', 'tasks', 'dispatches', 'pending_work', 'pendingWork', 'questions'):
        if label := _collection_has_active_work(run_obj.get(key)):
            return f'Run field {key}: {label}'
    return None


def _status_has_pending_work(status, *, finished=None, handed=()):
    """Return what pending work Pod status shows (field, item and state), or None."""
    if not isinstance(status, dict):
        return None
    finished = finished or {}
    for key in ('active_workers', 'pending_dispatches', 'pending', 'dispatches', 'workers', 'unaccepted'):
        val = status.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            return f'Pod status field {key}={val}'
        if isinstance(val, list) and (label := _collection_has_active_work(val)):
            return f'Pod status field {key}: {label}'
    records = status.get('assignment_records')
    if records is not None:
        if not isinstance(records, list):
            return 'Pod status field assignment_records is unreadable'
        for rec in records:
            if (_assignment_record_is_pending(rec)
                    and (not isinstance(rec, dict) or (rec.get('assignment') not in finished
                                                       and rec.get('assignment') not in handed))):
                return f'Pod assignment_records: {_work_item_label(rec)}'
    assignments = status.get('assignments')
    if isinstance(assignments, list):
        for item in assignments:
            if isinstance(item, dict):
                if _assignment_record_is_pending(item):
                    return f'Pod assignments: {_work_item_label(item)}'
            elif isinstance(item, str):
                text = item.strip()
                if (text and _POD_ASSIGNMENT_DISPLAY_SETTLED_RE.match(text) is None
                        and text.split(' ', 1)[0] not in handed):
                    match = _POD_ASSIGNMENT_DISPLAY_UNACCEPTED_RE.match(text)
                    if match is None or finished.get(match[1]) != match[2]:
                        return f'Pod assignments: {text[:80]!r}'
            elif item:
                return f'Pod assignments: {_work_item_label(item)}'
    elif assignments is not None:
        return 'Pod status field assignments is unreadable'
    return None


_HANDOVER_TASK_STATES = ('blocked', 'dispatched')
_TERMINAL_DISPATCH_STATES = ('completed', 'failed', 'cancelled', 'stopped')
_TERMINAL_WORKER_STATES = ('succeeded', 'failed', 'cancelled', 'stopped', 'released')


def _quota_dead_worker(worker, *, native=None, timeout=COORDINATOR_RECEIPT_CALL_TIMEOUT):
    """Return (pane handle, banner) for a dispatched worker whose pane's latest output is a usage-limit banner (#1286)."""
    import om_agents

    handle = worker.get('agentTerminalHandle')
    if worker.get('dispatchStatus') != 'dispatched' or not isinstance(handle, str) or not HANDLE.fullmatch(handle):
        return None
    shown = _local_call(native, 'terminal', 'show', '--terminal', handle, timeout=timeout)
    term = shown.get('terminal') if isinstance(shown, dict) else None
    if (not isinstance(term, dict) or term.get('handle') != handle or term.get('connected') is not True
            or term.get('orphaned') is True):
        return None
    provider = (worker.get('projection') or {}).get('provider')
    agent = provider.get('id') if isinstance(provider, dict) and isinstance(provider.get('id'), str) else None
    agent = agent or term.get('agentIdentity')
    agent = om_agents.normalize(agent.strip()) if isinstance(agent, str) and agent.strip() else None
    banner = _quota_dead_banner(term, agent, native=native, timeout=timeout, require_quiet=False)
    return (handle, banner) if banner is not None else None


def _route_switch_finished_dispatches(run_id, holder, *, prove_reports, native=None,
                                      timeout=COORDINATOR_RECEIPT_CALL_TIMEOUT, reasons=None, handovers=None):
    """Read the exact idle Run, returning reported dispatch-to-task bindings or None on a hold.

    On a hold, appends what held it (the read, item id and state) to `reasons` when given (#1284).
    With a `handovers` list (#1286), refused work moves to the successor instead of holding: a blocked
    Orca task whose every dispatch has ended, and a dispatched task whose one live worker pane shows a
    usage-limit banner as its latest output. Each is appended as a dict; any other live work still holds.
    """
    from om_core import orca_worker_page_problem
    from om_core import HOME, _open_orca_db_ro

    deadline = time.monotonic() + timeout

    def hold(why):
        if isinstance(reasons, list):
            reasons.append(why)
        return None

    def read(*args):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError('Orca Run work read timed out')
        reply = _local_call(native, 'orchestration', *args, timeout=remaining)
        if not isinstance(reply, dict):
            raise ValueError('Orca Run work read is malformed')
        return reply

    try:
        tasks_reply = read('task-list', '--run', run_id, '--full')
        tasks = tasks_reply.get('tasks')
        if (tasks_reply.get('runId') != run_id or tasks_reply.get('legacyReadOnly') is not False
                or not isinstance(tasks, list) or type(tasks_reply.get('count')) is not int
                or tasks_reply['count'] != len(tasks)):
            return hold(f'Orca task-list for Run {run_id} is unreadable or legacy read-only')
        task_results, open_tasks = {}, {}
        for task in tasks:
            if (not isinstance(task, dict) or task.get('run_id') != run_id
                    or not isinstance(task.get('id'), str) or not task['id']
                    or task['id'] in task_results or task['id'] in open_tasks):
                return hold(f'Orca task {_work_item_label(task)} is not finished')
            if task.get('status') in _TERMINAL_DISPATCH_STATES:
                task_results[task['id']] = (task['status'], task.get('result'))
            elif isinstance(handovers, list) and task.get('status') in _HANDOVER_TASK_STATES:
                open_tasks[task['id']] = {'task': task['id'], 'state': task['status'],
                                          'title': str(task.get('display_name') or '')[:120], 'dispatches': []}
            else:
                return hold(f'Orca task {_work_item_label(task)} is not finished')
        quota_dead = {}

        report_bindings = {}
        seen, cursors, cursor = set(), set(), None
        total = None
        while True:
            reply = read('worker-list', '--run', run_id, '--full', '--limit', '100',
                         *(('--cursor', cursor) if cursor else ()))
            if (orca_worker_page_problem(reply, len(seen))
                    or reply.get('scope') != {'source': 'flag', 'run': run_id}
                    or total not in (None, reply['page']['total'])):
                return hold(f'Orca worker-list page for Run {run_id} is unreadable')
            total = reply['page']['total']
            for worker in reply['workers']:
                dispatch_id, task_id = worker.get('dispatchId'), worker.get('taskId')
                state, dispatch_state = worker.get('workerState'), worker.get('dispatchStatus')
                projection = worker.get('projection') or {}
                stage = projection.get('stage') or {}
                if (worker.get('runId') != run_id or not isinstance(dispatch_id, str) or not dispatch_id
                        or dispatch_id in seen or not isinstance(task_id, str) or not task_id):
                    return hold(f'Orca worker {str(dispatch_id)[:60]} record is unreadable')
                if task_id in open_tasks:
                    open_tasks[task_id]['dispatches'].append(dispatch_id)
                if (dispatch_state not in _TERMINAL_DISPATCH_STATES
                        or state not in _TERMINAL_WORKER_STATES
                        or projection.get('outcome') == 'in_progress'
                        or stage.get('activity') in _ACTIVE_WORK_STATES
                        or stage.get('activity') in ('starting', 'finishing', 'thinking', 'streaming', 'tool')):
                    dead = None
                    if (open_tasks.get(task_id, {}).get('state') == 'dispatched' and task_id not in quota_dead
                            and deadline > time.monotonic()):
                        dead = _quota_dead_worker(worker, native=native,
                                                  timeout=max(0.001, deadline - time.monotonic()))
                    if dead is not None:
                        seen.add(dispatch_id)
                        quota_dead[task_id] = (dispatch_id, *dead)
                        continue
                    return hold(
                        f'Orca worker {str(dispatch_id)[:60]} (dispatch {str(dispatch_state)[:30]}, '
                        f'worker {str(state)[:30]}, activity {str(stage.get("activity"))[:30]}) is not finished'
                    )
                seen.add(dispatch_id)
                if not prove_reports:
                    continue
                task_status, raw_report = task_results.get(task_id, (None, None))
                if ((task_status, dispatch_state, state) not in
                        (('completed', 'completed', 'succeeded'), ('failed', 'failed', 'failed'))
                        or not isinstance(raw_report, str)):
                    continue
                try:
                    report = json.loads(raw_report)
                except (ValueError, RecursionError):
                    continue
                if (isinstance(report, dict) and report.get('provenance') == 'worker_report'
                        and report.get('outcome') == state
                        and isinstance(report.get('messageId'), str) and report['messageId']):
                    report_bindings[dispatch_id] = (task_id, state, report['messageId'])
            cursor = reply['page']['nextCursor']
            if cursor is None:
                break
            if cursor in cursors:
                return hold(f'Orca worker-list for Run {run_id} repeated a page cursor')
            cursors.add(cursor)

        handed = []
        for task_id, item in open_tasks.items():
            if item['state'] == 'dispatched':
                if task_id not in quota_dead:
                    return hold(f'Orca task {task_id} (state dispatched) has no worker that is finished or quota-dead')
                dispatch_id, handle, banner = quota_dead[task_id]
                item.update(dispatch=dispatch_id, terminal=handle, banner=banner[:160])
            handed.append(item)

        finished = {}
        if report_bindings:
            mailbox = f'run:{run_id}'
            # A Task result may belong to a retry of the same Task. Its worker_done message names the attempt.
            with contextlib.closing(_open_orca_db_ro(HOME / '.config/orca/orchestration.db')) as db:
                for dispatch_id, (task_id, outcome, message_id) in report_bindings.items():
                    if time.monotonic() >= deadline:
                        return hold(f'Orca worker report check for Run {run_id} timed out')
                    message = db.execute(
                        "SELECT payload FROM messages WHERE id = ? AND run_id = ? AND to_handle = ? AND type = 'worker_done'",
                        (message_id, run_id, mailbox),
                    ).fetchone()
                    if message is None or not isinstance(message['payload'], str):
                        continue
                    try:
                        payload = json.loads(message['payload'])
                    except (ValueError, RecursionError):
                        continue
                    if (isinstance(payload, dict) and payload.get('dispatchId') == dispatch_id
                            and payload.get('taskId') == task_id and payload.get('outcome') == outcome):
                        finished[dispatch_id] = task_id
        # An unread escalation or decision gate can be why a task is blocked: it holds too (review a1 advisory).
        questions = read('check', '--run', run_id, '--full', '--terminal', holder, '--peek', '--types',
                         'question,escalation,decision_gate')
        if questions.get('runId') != run_id or questions.get('messages') != [] or questions.get('count') != 0:
            messages = questions.get('messages')
            first = messages[0] if isinstance(messages, list) and messages else None
            return hold(
                f'Run {run_id} has {questions.get("count")!s:.10} unread question(s) or escalation(s) for {holder}'
                + (f', first {_work_item_label(first)}' if isinstance(first, dict) else '')
            )
        if isinstance(handovers, list):
            handovers.extend(handed)
        return finished
    except (OSError, ValueError, KeyError, TypeError, AttributeError, Refused, sqlite3.Error,
            subprocess.TimeoutExpired) as exc:
        return hold(f'Orca Run {run_id} work read failed ({type(exc).__name__})')


def _route_switch_has_pending_pod_work(worktree, status, finished_dispatches, handovers=()):
    """Distinguish a completed worker report from an assignment that can still be running.

    Returns what is still pending (field, item and state), or None (#1284). An assignment whose Orca
    task and dispatch were handed over (#1286) moves to the successor unsettled.
    """
    import om_pod_reads

    pending = _status_has_pending_work(status)
    if not pending:
        return None
    try:
        rows = [row for row in _list_pod_objectives(worktree, _run_pod)
                if row.run == status['run'] and row.objective == status.get('objective')]
        if len(rows) != 1 or rows[0].worktree != str(worktree):
            return f'{pending}; its Pod objective row for Run {status["run"]} is not unique in this worktree'
        row = rows[0]
        assignments = om_pod_reads.unaccepted_assignments(row, status)
        finished, handed = {}, set()
        handed_tasks = {item['task']: item for item in handovers}
        for assignment in assignments:
            dispatch_id, task_id = assignment['dispatch'], assignment['task']
            item = handed_tasks.get(task_id) if task_id else None
            if item is not None and dispatch_id and dispatch_id in (item.get('dispatch'), *item['dispatches']):
                item['assignment'] = assignment['assignment']
                item['objective'] = status.get('objective')
                handed.add(assignment['assignment'])
                continue
            if not dispatch_id or not task_id or finished_dispatches.get(dispatch_id) != task_id:
                return (f'Pod assignment {assignment["assignment"]} (dispatch {dispatch_id or "missing"}) '
                        'has no finished worker report')
            finished[assignment['assignment']] = assignment['role']
        return _status_has_pending_work(status, finished=finished, handed=handed)
    except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired) as exc:
        return f'{pending}; its Pod assignments could not be read ({type(exc).__name__})'


def _preflight_route_switch_launch(worktree, route, *, executable, native=None,
                                   timeout=COORDINATOR_RECEIPT_TIMEOUT):
    """Run fallible executable, AGY, worktree, and tab-title preflight checks before governed close."""
    import om_core as c
    from om_orca_names import is_branch_slug, raw_name, tab_title

    fail_code = 'coordinator_launch_unproved'
    if not valid_coordinator_route(route):
        raise Refused(fail_code, detail='Invalid coordinator route.')
    try:
        project, _ = direct_worktree(worktree)
        if not _is_registered_repo(project):
            raise Refused(fail_code)
        owner_uid = c.uidgid()[0]
        _resolve_coordinator_executable(route['agent'], executable, owner_uid=owner_uid)
    except Refused:
        raise Refused(fail_code, detail=f'Coordinator executable preflight failed for {route["agent"]}.') from None
    except (OSError, ValueError, KeyError, TypeError):
        raise Refused(fail_code, detail=f'Coordinator executable preflight failed for {route["agent"]}.') from None
    if route['agent'] == 'antigravity':
        _preflight_coordinator_agy(worktree, executable)
    try:
        wt_reply = _local_call(native, 'worktree', 'show', '--worktree', 'path:' + str(worktree),
                               timeout=min(COORDINATOR_RECEIPT_CALL_TIMEOUT, float(timeout)))
    except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
        raise Refused(fail_code, detail='Could not verify target worktree in Orca before route switch.') from None
    wt_row = wt_reply.get('worktree') if isinstance(wt_reply, dict) else None
    if (not isinstance(wt_row, dict)
            or wt_row.get('hostId') != 'local'
            or wt_row.get('isMainWorktree') is not False
            or wt_row.get('path') != str(worktree)
            or not isinstance(wt_row.get('id'), str)
            or not wt_row['id']):
        raise Refused(fail_code, detail='Target worktree failed Orca preflight before route switch.')
    display = (wt_row.get('displayName') or '').strip()
    workspace = display if display and not is_branch_slug(display) and not raw_name(display) else None
    desired = tab_title('coordinator', model=route['model'], effort=route['effort'],
                        repo=project, workspace=workspace, exception_card=None)
    if not desired:
        raise Refused(fail_code, detail='Could not compute coordinator tab title before route switch.')


def _other_runs_held_by(handle, run_id, *, native=None):
    """Return the other Run ids whose coordinator is `handle`; refuse when the Run inventory is incomplete."""
    import om_core as c

    cursor, cursors, others = None, set(), []
    for _ in range(RUN_LIST_MAX_PAGES):
        argv = ['orchestration', 'run-list', '--limit', str(RUN_LIST_PAGE_LIMIT), '--full']
        if cursor is not None:
            argv += ['--cursor', cursor]
        try:
            page = _local_call(native, *argv)
        except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
            page = None
        problem = c.orca_run_page_problem(page, RUN_LIST_PAGE_LIMIT)
        if problem:
            raise Refused('coordinator_active', detail=f'{problem}; refusing --route switch.')
        others += [row['id'] for row in page['runs']
                   if row['coordinator_handle'] == handle and row['id'] != run_id and row['legacy'] in (False, 0)]
        cursor = page['nextCursor']
        if cursor is None:
            return others
        if cursor in cursors:
            break
        cursors.add(cursor)
    raise Refused('coordinator_active', detail='Orca Run inventory did not end; refusing --route switch.')


def _refuse_shared_run_switch(worktree, objective_id, run_id):
    """Refuse a per-objective switch when the Run also coordinates other open Pod objectives (#1286).

    Closing its holder would leave those objectives without a coordinator. Checked for a holder living in
    another worktree, the theme job-seat shape whose Run holds several objectives.
    """
    try:
        others = sorted(row.objective for row in _list_pod_objectives(worktree, _run_pod)
                        if row.run == run_id and row.objective != objective_id)
    except Refused:
        raise Refused(
            'coordinator_active',
            detail=f'Could not list the Pod objectives on Run {run_id}; refusing --route switch.',
        ) from None
    if others:
        raise Refused(
            'coordinator_active',
            detail=(f'Run {run_id} also coordinates objective(s) {", ".join(others[:8])}'
                    f'{f" and {len(others) - 8} more" if len(others) > 8 else ""}; '
                    'a per-objective --route switch would leave them without a coordinator; '
                    'move the whole seat with --whole-seat.'),
        )


def _shared_run_switch_warning(worktree, objective_id, run_id):
    """What a plain --route switch must tell the lead when its Run holds other open objectives, or '' (#1285).

    The holder lives in this objective's worktree, so the switch goes ahead; the replacement resumes this
    objective only.
    """
    try:
        rows = _list_pod_objectives(worktree, _run_pod, timeout=30)
    except Refused:
        return (f'Could not list the Pod objectives on Run {run_id}. If it holds more than {objective_id}, tell the new '
                'coordinator to run pod resume --objective ID for each of the others.')
    others = sorted(row.objective for row in rows if row.run == run_id and row.objective != objective_id)
    unread = sorted(row.objective for row in rows if row.problem and row.objective != objective_id)
    notes = []
    if others:
        notes.append(f'Run {run_id} also coordinates objective(s) {", ".join(others)}; this switch resumes only '
                     f'{objective_id}. Tell the new coordinator to run pod resume --objective ID for each of the others.')
    if unread:
        notes.append(f'Pod could not read objective(s) {", ".join(unread)}; check whether Run {run_id} holds them.')
    return ' '.join(notes)


def _owner_wait_ids(waits):
    from om_owner_requests import IDENT

    return sorted({value for wait in waits if wait.get('type') == 'owner'
                   and isinstance(value := wait.get('value'), str) and IDENT.fullmatch(value)})


def _owner_wait_note(cards):
    return ('\nOwner cards awaiting an answer or delivery: ' + ', '.join(cards)
            + '. Check Run mail. The card IDs alone grant no approval.') if cards else ''


def _seat_objective_rows(worktree, objective_id, run_id):
    """Every open Pod objective on the Run for a --whole-seat switch, the given one first (#1286)."""
    try:
        rows = [row for row in _list_pod_objectives(worktree, _run_pod) if row.run == run_id]
    except Refused:
        raise Refused(
            'coordinator_active',
            detail=f'Could not list the Pod objectives on Run {run_id}; refusing --whole-seat switch.',
        ) from None
    primary = [row for row in rows if row.objective == objective_id]
    if len(primary) != 1 or primary[0].worktree != str(worktree):
        raise Refused('coordinator_active',
                      detail=f'Objective {objective_id} is not listed once on Run {run_id}; refusing --whole-seat switch.')
    others = sorted((row for row in rows if row.objective != objective_id), key=lambda row: row.objective)
    for row in others:
        if row.problem or not row.worktree or _normalize_coordinator_worktree(row.worktree) is None:
            raise Refused('coordinator_active',
                          detail=f'Objective {row.objective} on Run {run_id} has no readable worktree; refusing --whole-seat switch.')
    return [primary[0], *others]


def _read_seat_status(row, run_id, *, status_reader=None):
    """Read and check one seat objective's Pod status: open, same objective, same Run (#1286)."""
    try:
        status = (
            status_reader(pathlib.Path(row.worktree)) if callable(status_reader)
            else _read_worktree_pod_status(row.worktree, objective=row.objective,
                                           timeout=COORDINATOR_RESUME_POD_STATUS_TIMEOUT)
        )
    except (OSError, ValueError, Refused, subprocess.TimeoutExpired):
        status = None
    if (not isinstance(status, dict) or status.get('state') != 'open' or status.get('objective') != row.objective
            or status.get('run') != run_id):
        raise Refused('coordinator_active',
                      detail=f'Seat objective {row.objective} is not open on Run {run_id}; refusing --whole-seat switch.')
    return status


def _seat_pending_pod_work(seat, finished_dispatches, handovers):
    """Pod pending-work check for each other seat objective in its own worktree, or None (#1286)."""
    for row, status in seat:
        if pending := _route_switch_has_pending_pod_work(pathlib.Path(row.worktree), status,
                                                         finished_dispatches, handovers):
            return f'seat objective {row.objective}: {pending}'
    return None


def _adopt_other_worktree_holder(prior_pane, run_id, *, native=None):
    """Make a verified Run holder living in another worktree switchable (#1284, theme job-*-coordinator).

    The pane must hold no other Run; its placement, idle state and usage-limit banner are read as for a
    pane in the objective worktree. The scan keeps such a holder non-idle so Watch never moves it.
    """
    from om_orca_names import ORCA_SNAPSHOT_LIMIT

    term = prior_pane['terminal']
    handle = term['handle']
    others = _other_runs_held_by(handle, run_id, native=native)
    if others:
        raise Refused(
            'coordinator_active',
            detail=(f'Holder {handle} in {term.get("worktreePath")} also coordinates Run(s) '
                    f'{", ".join(others[:5])}; refusing --route switch.'),
        )
    try:
        inv = _local_call(native, 'worktree', 'ps', '--limit', str(ORCA_SNAPSHOT_LIMIT))
        _, placement = coordinator_workspace(term, inv)
    except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
        placement = None
    idle = _terminal_is_idle(handle, native=native, term_raw=term)
    quota_banner = None if idle else _quota_dead_banner(term, prior_pane.get('agent'), native=native, require_quiet=False)
    prior_pane.update(placement=placement, idle=idle or quota_banner is not None, quota_banner=quota_banner)
    return prior_pane


def _verify_route_switch_close_boundary(wt, objective_id, prior_pane, *, run_id, run_holder,
                                        run_pane_key=None, status_reader=None, native=None,
                                        timeout=COORDINATOR_RECEIPT_CALL_TIMEOUT, seat_rows=(),
                                        seat_status_reader=None, whole_seat=False, owner_waits=None):
    """Immediately before governed close on `--route`, recheck objective, holder, incarnation, placement, idle & work."""
    from om_orca_names import ORCA_SNAPSHOT_LIMIT

    prior_term = prior_pane['terminal']
    prior_handle = prior_term['handle']
    initial_binding = coordinator_terminal_binding(prior_term)
    initial_placement = prior_pane.get('placement')
    if not _valid_coordinator_placement(initial_placement):
        raise Refused('coordinator_active', detail=f'Prior coordinator pane {prior_handle} placement is unverified.')

    # 1. Objective open + exact Run + no pending Pod work.
    if callable(status_reader):
        try:
            fresh_status = status_reader(wt)
        except (OSError, ValueError, Refused, subprocess.TimeoutExpired):
            raise Refused(
                'coordinator_objective_missing',
                detail='Could not re-verify objective status before route switch close.',
            ) from None
        if (not isinstance(fresh_status, dict) or fresh_status.get('state') != 'open'
                or fresh_status.get('objective') != objective_id):
            raise Refused(
                'coordinator_objective_missing',
                detail='Objective is no longer open before route switch close.',
            )
        fresh_run = (
            fresh_status.get('run').strip()
            if isinstance(fresh_status.get('run'), str) and fresh_status.get('run').strip()
            else None
        )
        if fresh_run != run_id:
            raise Refused(
                'coordinator_active',
                detail=f'Objective {objective_id} Run changed ({run_id} -> {fresh_run or "none"}) before close.',
            )
    else:
        fresh_status = None

    # 2. Run open + exact holder + pane key + no pending Run work.
    fresh_run_obj, fresh_holder, fresh_pk = _read_open_coordinator_run(run_id, native=native, timeout=timeout)
    if fresh_holder != prior_handle or fresh_holder != run_holder:
        raise Refused(
            'coordinator_active',
            detail=f'Prior coordinator pane {prior_handle} is no longer the Run {run_id} holder before close.',
        )
    expected_pk = f"{initial_binding['tabId']}:{initial_binding['leafId']}"
    if (run_pane_key is not None and expected_pk != run_pane_key) or (fresh_pk is not None and fresh_pk != expected_pk):
        raise Refused(
            'coordinator_active',
            detail=f'Run {run_id} pane key drifted before route switch close.',
        )
    if run_pending := _run_has_pending_work(fresh_run_obj):
        raise Refused(
            'coordinator_active',
            detail=f'Run {run_id} has pending or active work before route switch close ({run_pending}).',
        )
    # A --whole-seat switch lists the Run's objectives again and re-reads every other one (#1286).
    if whole_seat:
        listed = {(row.objective, row.worktree) for row in _seat_objective_rows(wt, objective_id, run_id)[1:]}
        if listed != {(row.objective, row.worktree) for row in seat_rows}:
            raise Refused('coordinator_active',
                          detail=f'The objectives on Run {run_id} changed before close; refusing --whole-seat switch.')
    seat = [(row, _read_seat_status(row, run_id, status_reader=seat_status_reader)) for row in seat_rows]
    if owner_waits is not None:
        owner_waits[:] = _owner_wait_ids(wait for job in (fresh_status, *(s for _, s in seat))
                                       for wait in (job or {}).get('waits') or () if isinstance(wait, dict))
    hold_reasons, handovers = [], []
    finished_dispatches = _route_switch_finished_dispatches(
        run_id, fresh_holder,
        prove_reports=any(_status_has_pending_work(st) for st in (fresh_status, *(st for _, st in seat))),
        native=native, timeout=timeout, reasons=hold_reasons, handovers=handovers,
    )
    pending = (hold_reasons[0] if hold_reasons else 'Orca Run work unproved') if finished_dispatches is None else (
        _route_switch_has_pending_pod_work(wt, fresh_status, finished_dispatches, handovers)
        or _seat_pending_pod_work(seat, finished_dispatches, handovers))
    if pending:
        raise Refused(
            'coordinator_active',
            detail=f'Objective {objective_id} or Run {run_id} has pending work before route switch close ({pending}).',
        )
    # Save the handover once the work is proved and before the final pane re-reads below, so the last
    # checks stay next to the close (review a1 advisory). A failed write keeps the old pane.
    if handovers:
        _write_route_switch_handovers(wt, objective_id, run_id, prior_handle, handovers, seat_rows=seat_rows)

    # 3. Terminal incarnation, binding, connected, non-orphaned, no draft/pending work.
    try:
        shown = _local_call(native, 'terminal', 'show', '--terminal', prior_handle, timeout=timeout)
        fresh_term = shown.get('terminal') if isinstance(shown, dict) else None
        fresh_binding = coordinator_terminal_binding(fresh_term)
    except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
        raise Refused('coordinator_active', detail=f'Prior coordinator pane {prior_handle} could not be re-verified.') from None
    if (fresh_binding != initial_binding
            or fresh_term.get('executionHostId') != 'local'
            or fresh_term.get('connected') is not True
            or fresh_term.get('orphaned') is True):
        raise Refused(
            'coordinator_active',
            detail=f'Prior coordinator pane {prior_handle} identity or incarnation changed before close.',
        )
    # Only a pane the scan already read as quota-dead may skip the draft, busy and idle guards, and only while
    # its banner is still the latest output (#1284).
    fresh_quota_banner = (
        _quota_dead_banner(fresh_term, prior_pane.get('agent'), native=native, timeout=timeout, require_quiet=False)
        if prior_pane.get('quota_banner') else None
    )
    if _read_active_coordinator_handoff(wt, fresh_term) is not None or (
            fresh_quota_banner is None
            and (fresh_term.get('draft') or fresh_term.get('busy') is True or fresh_term.get('pendingInput'))):
        raise Refused(
            'coordinator_active',
            detail=f'Prior coordinator pane {prior_handle} has pending work or active handoff before close.',
        )

    # 4. Placement unchanged.
    try:
        fresh_inv = _local_call(native, 'worktree', 'ps', '--limit', str(ORCA_SNAPSHOT_LIMIT), timeout=timeout)
        _, fresh_placement = coordinator_workspace(fresh_term, fresh_inv)
    except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
        raise Refused('coordinator_active', detail=f'Could not re-verify placement for {prior_handle} before close.') from None
    if fresh_placement != initial_placement:
        raise Refused(
            'coordinator_active',
            detail=f'Prior coordinator pane {prior_handle} placement changed before close.',
        )

    # 5. Idle state immediately before close; a pane whose latest output is a usage-limit banner is refused, not working.
    #    A pane idle at the scan can start retrying against that banner meanwhile, so read it again here; the draft
    #    guards in steps 3 and 6 still apply to such a pane.
    if (fresh_quota_banner is None
            and not _terminal_is_idle(prior_handle, native=native, term_raw=fresh_term, timeout=timeout)
            and _quota_dead_banner(fresh_term, prior_pane.get('agent'), native=native, timeout=timeout,
                                   require_quiet=False) is None):
        raise Refused(
            'coordinator_active',
            detail=f'Prior coordinator pane {prior_handle} became active before route switch close.',
        )

    # 6. Check Orca's documented draft source (`terminal read`) immediately before close;
    #    fail closed on an unreadable result or any unsent draft / pending input.
    try:
        read_reply = _local_call(
            native, 'terminal', 'read', '--terminal', prior_handle, '--limit', '1',
            timeout=timeout,
        )
    except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
        raise Refused(
            'coordinator_active',
            detail=f'Prior coordinator pane {prior_handle} draft state could not be read before close.',
        ) from None
    read_term = read_reply.get('terminal') if isinstance(read_reply, dict) else None
    if (not isinstance(read_term, dict)
            or read_term.get('handle') != prior_handle
            or read_term.get('status') not in ('running', 'exited')
            or not isinstance(read_term.get('tail'), list)
            or not all(isinstance(row, str) for row in read_term['tail'])):
        raise Refused(
            'coordinator_active',
            detail=f'Prior coordinator pane {prior_handle} returned an unreadable terminal read reply before close.',
        )
    if fresh_quota_banner is not None:
        try:
            reshown = _local_call(native, 'terminal', 'show', '--terminal', prior_handle, timeout=timeout)
            reshown_term = reshown.get('terminal') if isinstance(reshown, dict) else None
            if coordinator_terminal_binding(reshown_term) != initial_binding:
                reshown_term = None
        except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
            reshown_term = None
        fresh_quota_banner = (
            _quota_dead_banner(reshown_term, prior_pane.get('agent'), native=native, timeout=timeout,
                               require_quiet=False)
            if reshown_term is not None else None
        )
    if fresh_quota_banner is None and (
            read_term.get('draft') or read_term.get('pendingInput') or read_term.get('busy') is True):
        raise Refused(
            'coordinator_active',
            detail=f'Prior coordinator pane {prior_handle} has an unsent draft or pending input before close.',
        )
    return handovers


ROUTE_SWITCH_HANDOVER_DECISION_MAX = 480
COORDINATOR_HANDOVER_SCHEMA = 'ce-coordinator-handover/v1'
COORDINATOR_HANDOVER_MAX_AGE = 7 * 86400
ROUTE_SWITCH_HANDOVER_STEPS = (
    'For each: stop a quota-dead dispatch first (orca orchestration worker-stop --dispatch ID), settle its Pod '
    'assignment, then answer what it waits on or re-dispatch its work on the next route of its profile chain.'
)


def _route_switch_handover_label(item):
    """One handed-over Orca task as `task_x blocked (a12)` or `task_x dispatched ctx_y in term_z quota-dead (a13)`."""
    label = f"{item['task']} {item['state']}"
    if item.get('dispatch'):
        label += f" {item['dispatch']} in {item['terminal']} quota-dead"
    if item.get('assignment'):
        label += f" ({item['assignment']})"
    return label


def _route_switch_handover_decisions(prior_handle, handovers):
    """Pod decision lines naming the work handed to the successor, each at most ROUTE_SWITCH_HANDOVER_DECISION_MAX."""
    head = f'Route switch handover from {prior_handle}; re-dispatch on the next route of each profile chain: '
    decisions, labels = [], []
    for item in handovers:
        label = _route_switch_handover_label(item)
        if labels and len(head) + len('; '.join((*labels, label))) + 1 > ROUTE_SWITCH_HANDOVER_DECISION_MAX:
            decisions.append(head + '; '.join(labels) + '.')
            labels = []
        labels.append(label)
    if labels:
        decisions.append(head + '; '.join(labels) + '.')
    return decisions


def _write_route_switch_handovers(wt, objective_id, run_id, prior_handle, handovers, *, seat_rows=()):
    """Save the handed-over work beside each objective's receipts before the old pane closes (#1286).

    Pod lets only the conversation that owns an objective record a decision, so the launcher cannot; the
    successor records these lines after `pod resume`. On a --whole-seat switch each objective gets its own
    items; Run-level items that match no assignment go to every objective of the seat.
    """
    from om_admin_store import canonical
    from om_roles_thin import RecordError, write_status_file

    targets = [(objective_id, str(wt))] + [(row.objective, row.worktree) for row in seat_rows]
    seat_ids = {target for target, _ in targets}
    try:
        for target, target_wt in targets:
            items = [item for item in handovers
                     if len(targets) == 1 or item.get('objective') == target or item.get('objective') not in seat_ids]
            if not items:
                continue
            payload = canonical({
                'schema': COORDINATOR_HANDOVER_SCHEMA, 'objective': target, 'run': run_id,
                'decisions': _route_switch_handover_decisions(prior_handle, items),
            })
            if len(payload) > STATUS_FILE_MAX_BYTES:
                raise ValueError(f'{len(items)} handed-over items for {target} do not fit; settle some first')
            write_status_file(coordinator_handover_path(target_wt, prior_handle), payload)
    except (OSError, ValueError, KeyError, TypeError, Refused, RecordError) as exc:
        why = str(exc) if type(exc) is ValueError else type(exc).__name__
        raise Refused(
            'coordinator_active',
            detail=f'Could not save the route switch handover ({why}); refusing to close {prior_handle}.',
        ) from None


def recorded_route_switch_handovers(worktree, objective_id, run_id):
    """Commands that record the newest saved handover for this objective and Run in Pod, or () (#1286).

    The last one removes the file, so a later resume repeats the list only until the successor has recorded it.
    """
    from om_roles_thin import RecordError, read_status_file

    best, best_at = (), time.time() - COORDINATOR_HANDOVER_MAX_AGE
    try:
        for path in coordinator_status_path(worktree, 'term_scan').parent.glob('*.coordinator-handover'):
            saved_at = path.lstat().st_mtime
            if saved_at <= best_at:
                continue
            with contextlib.suppress(OSError, ValueError, RecordError):
                record = read_status_file(path)
                decisions = record.get('decisions') if isinstance(record, dict) else None
                if (record and record.get('schema') == COORDINATOR_HANDOVER_SCHEMA
                        and record.get('objective') == objective_id and record.get('run') == run_id
                        and isinstance(decisions, list) and decisions
                        and all(isinstance(line, str) and line.isprintable()
                                and len(line) <= ROUTE_SWITCH_HANDOVER_DECISION_MAX for line in decisions)):
                    best_at = saved_at
                    best = (*(f'pod record --objective {objective_id} --decision {shlex.quote(line)}' for line in decisions),
                            f'rm -f {shlex.quote(str(path))}')
    except (OSError, ValueError, KeyError, TypeError, Refused, RecordError):
        return ()
    return best


def _route_switch_handover_record_line(commands):
    """Tell the successor to record each saved handover line once `pod resume` made it the owner."""
    return 'Right after pod resume, record this handover in Pod and remove its saved copy: ' + ' && '.join(commands)


def _route_switch_summary(route_switch):
    if route_switch.get('owner_card'):
        evidence = f"owner card {route_switch['owner_card']}"
    elif route_switch.get('owner_words'):
        evidence = f"owner words: {route_switch['owner_words']}"
    else:
        evidence = 'verified lead in-chain route switch'
    scope = 'in-chain' if route_switch.get('in_chain') else 'out-of-chain'
    return scope, evidence


def _coordinator_route_switch_decision(route, route_switch):
    """Format the Pod decision line recording a lead-ordered coordinator route switch."""
    route_str = f"{route['agent']}/{route['model']}/{route['effort']}"
    scope, evidence = _route_switch_summary(route_switch)
    return (
        f"Coordinator route switch ({route_switch['reason']}): {route_str} "
        f"({scope}, reserved tier {route_switch['reserved_tier']}; {evidence}; "
        f"lead Run {route_switch['lead_run']})."
    )


def _coordinator_resume_prompt(objective_id, route, selection, *, prior_route=None, handoff_reason=None,
                               refusal_reason=None, run_id=None, route_switch=None, handovers=None,
                               handover_commands=()):
    """Build concise continuation prompt instructing the resumed coordinator to run `pod resume`."""
    from om_orca_names import short_effort, short_model
    from om_roles_thin import COORDINATOR_ROUTES_BY_TIER, coordinator_route_tier

    route_str = f"{route['agent']}/{route['model']}/{route['effort']}"
    is_route_switch = handoff_reason == 'lead_route_switch' and isinstance(route_switch, dict)
    if is_route_switch:
        scope, evidence = _route_switch_summary(route_switch)
        route_note = (
            f"lead-ordered route switch ({route_switch['reason']}, {scope}, "
            f"reserved tier {route_switch['reserved_tier']}; {evidence}; "
            f"lead Run {route_switch['lead_run']})"
        )
        decision = _coordinator_route_switch_decision(route, route_switch)
        prior_line = (
            f"Previous route: {prior_route['agent']}/{prior_route['model']}/{prior_route['effort']}."
            if isinstance(prior_route, dict) and valid_coordinator_route(prior_route) else None
        )
    else:
        sel_reserved = selection.get('reserved_tier') if isinstance(selection, dict) else None
        tier = (
            sel_reserved if sel_reserved in ('standard', 'complex')
            else (_route_reserved_tier(prior_route) or coordinator_route_tier(route) or 'standard')
        )
        reserved_chain = COORDINATOR_ROUTES_BY_TIER[tier]
        chain_str = ' -> '.join(
            f'{short_model(step["model"]).title()} {short_effort(step["effort"])}'
            for step in reserved_chain
        )
        if route in reserved_chain:
            resolved_step = next(
                (idx + 1 for idx, step in enumerate(reserved_chain) if step == route),
                selection.get('step_index') or 1,
            )
            why = f"step {resolved_step} of permanent coordinator fallback chain ({chain_str})"
        else:
            why = f"kept out-of-chain route; reserved {tier} coordinator fallback chain ({chain_str})"
        skips = _format_selection_skips(selection.get('skips'))
        if skips:
            why += f"; skipped: {skips}"
        if handoff_reason == 'quota_refusal':
            why += '; prior provider quota handoff'
        elif handoff_reason == 'content_refusal':
            why += '; prior provider content refusal handoff'
        route_note = f"{why}; no owner card"
        decision = f"Coordinator resume tier: {tier}. Route: {route_str} ({why})."
        prior_line = (
            f"Previous step: {prior_route['agent']}/{prior_route['model']}/{prior_route['effort']}."
            if coordinator_route_tier(prior_route, recorded=True) is not None else None
        )

    lines = [
        f"Resume open objective {objective_id} in this worktree.",
        f"Route: {route_str} ({route_note}).",
        f"First run: pod resume --objective {objective_id}",
    ]
    if prior_line is not None:
        lines.insert(2, prior_line)
    if isinstance(run_id, str) and run_id.strip():
        lines.append(
            f'Then drain any unread Run mail: orca orchestration check --run {run_id.strip()} --terminal "$ORCA_TERMINAL_HANDLE"'
        )
    lines.extend((
        "Read /usr/local/lib/om/templates/roles/coordinator.md and /etc/om/AGENTS.md, check `pod status --local --json`, and continue from the recorded note and state.",
        f"Record the route after resuming: pod record --decision {shlex.quote(decision)}",
        *((
            "Handed over from the previous coordinator: "
            + '; '.join(_route_switch_handover_label(item) for item in handovers)
            + f". {ROUTE_SWITCH_HANDOVER_STEPS}",
        ) if is_route_switch and handovers else ()),
        *((
            _route_switch_handover_record_line(handover_commands)
            + ('' if handovers else f' {ROUTE_SWITCH_HANDOVER_STEPS} Skip work that is already settled.'),
        ) if handover_commands else ()),
        "If the issue's label now selects a different tier, record that change with "
        "pod record --decision and keep the recorded tier for this objective.",
    ))
    return '\n'.join(lines)


def _coordinator_seat_resume_prompt(objective_ids, route, route_switch, *, run_id, prior_route=None, handovers=(),
                                    handover_commands=None):
    """Continuation prompt for a --whole-seat switch: resume each objective in turn, recording each first (#1286).

    Each objective is resumed and its route decision recorded before the next starts, so a pane restart
    mid-resume leaves every objective either resumed (decision recorded) or untouched.
    """
    route_str = f"{route['agent']}/{route['model']}/{route['effort']}"
    scope, evidence = _route_switch_summary(route_switch)
    decision = _coordinator_route_switch_decision(route, route_switch)
    lines = [
        f"Resume the whole coordinator seat for Run {run_id}, objectives: {', '.join(objective_ids)}.",
        f"Route: {route_str} (lead-ordered whole-seat route switch, {scope}, reserved tier "
        f"{route_switch['reserved_tier']}; {evidence}; lead Run {route_switch['lead_run']}).",
    ]
    if isinstance(prior_route, dict) and valid_coordinator_route(prior_route):
        lines.append(f"Previous route: {prior_route['agent']}/{prior_route['model']}/{prior_route['effort']}.")
    lines.append("Resume the objectives one at a time, in this order. Finish both steps for one before the next; "
                 "a pod decision already showing this route means that objective is done:")
    for idx, objective_id in enumerate(objective_ids, 1):
        lines.append(f"{idx}. pod resume --objective {objective_id} && "
                     f"pod record --objective {objective_id} --decision {shlex.quote(decision)}")
    lines.append(f'Then drain any unread Run mail: orca orchestration check --run {run_id} --terminal "$ORCA_TERMINAL_HANDLE"')
    lines.append("Read /usr/local/lib/om/templates/roles/coordinator.md and /etc/om/AGENTS.md, check "
                 "`pod status --objective ID --json` for each objective, and continue from its recorded note and state.")
    for objective_id in objective_ids:
        items = [item for item in handovers if item.get('objective') in (objective_id, None)]
        if items:
            lines.append(f"Handed over for {objective_id}: "
                         + '; '.join(_route_switch_handover_label(item) for item in items)
                         + f". {ROUTE_SWITCH_HANDOVER_STEPS}")
        if commands := (handover_commands or {}).get(objective_id):
            lines.append(_route_switch_handover_record_line(commands))
    return '\n'.join(lines)


def resume_coordinator(worktree, *, objective=None, refused_reason=None, refused_agent=None,
                       route=None, owner_card=None, words=None,
                       wait_ms=COORDINATOR_RESUME_WAIT_MS, send_prompt=True,
                       cleanup_bare_shells=True, native=None, pod_status_reader=None, pod_config_reader=None,
                       quota_reader=None, claude_reader=None, lead_verifier=None, owner_card_verifier=None,
                       now=None, enforce_lead_parent=False, whole_seat=False):
    """Automatically resume an idle, restored, or quota-refused coordinator, or execute a lead-ordered route switch.

    With whole_seat (lead switch only, #1286), a holder living in another worktree moves with every open Pod
    objective on its Run: the replacement opens in the holder's worktree and resumes each objective in turn.
    """
    import om_agents
    import om_quota_handoff as qh
    from om_owner_requests import IDENT
    from om_redact import sanitize
    from om_roles_thin import COORDINATOR_ROUTES_BY_TIER, agent_executable, coordinator_route_tier

    wt = _normalize_coordinator_worktree(str(worktree))
    if wt is None:
        raise Refused('coordinator_launch_unproved', detail='Invalid coordinator worktree path.')
    reserved_detail = reserved_role_worktree_reason(wt, check_git=True)
    if reserved_detail is not None:
        raise Refused('reserved_role_worktree', detail=reserved_detail)
    project, _ = direct_worktree(wt)
    if not _is_registered_repo(project):
        raise Refused('coordinator_launch_unproved', detail='Worktree repository is not registered.')

    if route is None and (owner_card is not None or words is not None):
        raise Refused(
            'coordinator_owner_evidence_invalid',
            detail='--owner-card and --words are only valid with --route.',
        )
    if route is not None and (refused_reason is not None or refused_agent is not None):
        raise Refused(
            'coordinator_route_invalid',
            detail='--route cannot be combined with --refused-reason or --refused-agent.',
        )
    if owner_card is not None and words is not None:
        raise Refused(
            'coordinator_owner_evidence_invalid',
            detail='Supply either --owner-card or --words, not both.',
        )
    if whole_seat and route is None:
        raise Refused('coordinator_route_invalid', detail='--whole-seat is only valid with --route.')

    explicit_route = None
    lead_run = None
    clean_words = None
    raw_pod_config = _UNSET
    if route is not None:
        explicit_route = _parse_coordinator_route_arg(route)
        lead_run = _verify_repository_lead_caller(project, native=native, lead_verifier=lead_verifier)
        if owner_card is not None:
            if not isinstance(owner_card, str) or not IDENT.fullmatch(owner_card):
                raise Refused(
                    'coordinator_owner_evidence_invalid',
                    detail='Invalid --owner-card ID; expected exact oq-<24 hex> format.',
                )
        if words is not None:
            clean_words = _normalize_owner_words(words)
            if clean_words is None:
                raise Refused(
                    'coordinator_owner_evidence_invalid',
                    detail='Invalid --words value; supply bounded non-empty, non-secret owner words that are not a refusal.',
                )
        raw_pod_config = _read_pod_config_raw(pod_config_reader=pod_config_reader)
        _verify_pod_route_enabled(explicit_route, raw_config=raw_pod_config)

    explicit_refused_agent = None
    if refused_agent is not None:
        if not isinstance(refused_agent, str) or not refused_agent.strip():
            raise Refused('coordinator_refused_provider_unknown', detail='Invalid --refused-agent value.')
        norm_agent = om_agents.normalize(refused_agent.strip())
        if not om_agents.is_agent(norm_agent):
            raise Refused('coordinator_refused_provider_unknown', detail='Unsupported --refused-agent value.')
        explicit_refused_agent = norm_agent

    with _coordinator_worktree_lock(wt), contextlib.ExitStack() as seat_locks:
        seat_rows, launch_wt = [], wt
        try:
            status = (
                pod_status_reader(wt) if callable(pod_status_reader)
                else _read_worktree_pod_status(wt, objective=objective, timeout=COORDINATOR_RESUME_POD_STATUS_TIMEOUT)
            )
        except (OSError, ValueError, Refused, subprocess.TimeoutExpired):
            raise Refused('coordinator_objective_missing', detail='Could not read `pod status --local --json`.') from None
        if not isinstance(status, dict) or status.get('state') != 'open' or not isinstance(status.get('objective'), str) or not status['objective'].strip():
            raise Refused('coordinator_objective_missing', detail='Worktree has no open Pod objective to resume.')
        objective_id = status['objective'].strip()
        if objective is not None and objective != objective_id:
            raise Refused(
                'coordinator_objective_missing',
                detail=f'Requested objective {objective} does not match open worktree objective {objective_id}.',
            )
        reserved_status = reserved_role_worktree_reason(wt, branch=status.get('branch'))
        if reserved_status is not None:
            raise Refused('reserved_role_worktree', detail=reserved_status)
        if enforce_lead_parent:
            _ensure_coordinator_lead_parent(wt, project, native=native)
        issue_tier, issue_texts = _coordinator_objective_tier_inputs(wt, status)
        run_id = status.get('run') if isinstance(status.get('run'), str) and status.get('run').strip() else None
        receipt_scope = {'objective': objective_id, 'run': run_id}
        run_obj = None
        run_pane_key = None
        run_holder_unreadable = False
        if explicit_route is not None:
            run_obj, run_holder, run_pane_key = _read_open_coordinator_run(run_id, native=native)
        else:
            try:
                run_holder = _run_coordinator_holder(run_id, native=native, raise_on_error=True)
            except Refused as exc:
                if exc.code == 'coordinator_run_standing':
                    raise
                run_holder = None
                run_holder_unreadable = True
        scan = _worktree_coordinator_panes(
            wt, native=native, run_id=run_id, run_holder=run_holder, return_bare_shells=True,
            objective=objective_id,
        )
        if isinstance(scan, tuple) and len(scan) == 2:
            panes, bare_shells = scan
        else:
            panes, bare_shells = list(scan), []
        if len(panes) > 1:
            handles = ', '.join(p['terminal']['handle'] for p in panes)
            raise Refused('coordinator_active', detail=f'Multiple live coordinator panes already open ({handles}); refusing overlap.')
        prior_pane = panes[0] if panes else None
        prior_handle = prior_pane['terminal']['handle'] if prior_pane else None
        if prior_pane is None and run_id is not None and run_holder_unreadable:
            raise Refused(
                'coordinator_active',
                detail=f'Could not verify current Run {run_id} coordinator holder; refusing absent-seat recovery.',
            )
        holder_route = (
            prior_pane.get('route') if prior_pane is not None
            else _stored_coordinator_receipt_route(wt, run_holder, **receipt_scope)
        )
        if _route_reserved_tier(holder_route) is None:
            holder_route = _latest_stored_coordinator_receipt_route(wt, **receipt_scope) or holder_route
        bound_tier = _coordinator_resume_tier(prior_pane, holder_route, issue_tier)
        if bound_tier is None and isinstance(status.get('source'), str):
            bound_tier = 'standard'
        _require_coordinator_complex_label(bound_tier, *issue_texts, project=project)
        shared_run_warning = ''

        if explicit_route is not None:
            if prior_pane is None:
                sleeping_note = ''
                with contextlib.suppress(Exception):
                    ag_rep = _local_call(native, 'agent', 'list', '--worktree', 'path:' + str(wt),
                                         timeout=COORDINATOR_RECEIPT_CALL_TIMEOUT)
                    if isinstance(ag_rep, dict) and isinstance(ag_rep.get('agents'), list) and ag_rep['agents']:
                        sleeping_note = ' (sleeping agent session present)'
                raise Refused(
                    'coordinator_active',
                    detail=f'No live verified coordinator holder pane in {wt}{sleeping_note}; refusing --route switch on absent seat.',
                )
            if prior_pane.get('is_holder') is not True or prior_handle != run_holder:
                raise Refused(
                    'coordinator_active',
                    detail=f'Pane {prior_handle} is not the verified Run {run_id} holder ({run_holder}); refusing --route switch.',
                )
            if whole_seat and not prior_pane.get('other_worktree'):
                raise Refused(
                    'coordinator_active',
                    detail=(f'--whole-seat moves a Run holder living in another worktree; {prior_handle} lives in {wt}. '
                            'If its Run has more objectives, pass the --worktree of one of those.'),
                )
            if prior_pane.get('other_worktree'):
                _adopt_other_worktree_holder(prior_pane, run_id, native=native)
                if whole_seat:
                    launch_wt = _normalize_coordinator_worktree(str(prior_pane['terminal'].get('worktreePath') or ''))
                    if launch_wt is None or reserved_role_worktree_reason(launch_wt, check_git=True) is not None:
                        raise Refused('coordinator_active',
                                      detail=f'Holder {prior_handle} worktree cannot host the seat; refusing --whole-seat switch.')
                    seat_locks.enter_context(_coordinator_worktree_lock(launch_wt))
                    seat_rows = _seat_objective_rows(wt, objective_id, run_id)[1:]
                else:
                    _refuse_shared_run_switch(wt, objective_id, run_id)
            else:
                shared_run_warning = _shared_run_switch_warning(wt, objective_id, run_id)
            if (not prior_pane.get('other_worktree') and not prior_pane.get('idle')
                    and not prior_pane.get('booting')):
                # #1286: Codex redraws its footer every few seconds, so the scan's quiet gate never reads the
                # screen of a quota-dead pane; a lead switch reads it now, and the banner must be the latest output.
                with contextlib.suppress(OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
                    banner = _quota_dead_banner(prior_pane['terminal'], prior_pane.get('agent'), native=native,
                                                require_quiet=False)
                    if banner is not None:
                        prior_pane.update(idle=True, quota_banner=banner)
            try:
                holder_binding = coordinator_terminal_binding(prior_pane['terminal'])
            except Refused:
                raise Refused(
                    'coordinator_active',
                    detail=f'Holder pane {prior_handle} binding could not be verified; refusing --route switch.',
                ) from None
            if (run_pane_key is not None
                    and f"{holder_binding['tabId']}:{holder_binding['leafId']}" != run_pane_key):
                raise Refused(
                    'coordinator_active',
                    detail=f'Holder pane {prior_handle} pane key does not match Run {run_id}; refusing --route switch.',
                )
            if not _valid_coordinator_placement(prior_pane.get('placement')):
                raise Refused(
                    'coordinator_active',
                    detail=f'Holder pane {prior_handle} placement could not be verified; refusing --route switch.',
                )
            seat = [(row, _read_seat_status(row, run_id, status_reader=pod_status_reader)) for row in seat_rows]
            # Only a verified text source returns no tier with a source string. Keep the holder’s reservation.
            primary = issue_tier or ('standard' if isinstance(status.get('source'), str) else None)
            for row, seat_status in seat:
                seat_path = pathlib.Path(row.worktree)
                seat_tier, seat_texts = _coordinator_objective_tier_inputs(seat_path, seat_status)
                if seat_texts:
                    _require_coordinator_complex_label(seat_tier, *seat_texts, project=direct_worktree(seat_path)[0])
                if seat_tier is None and isinstance(seat_status.get('source'), str):
                    seat_tier = 'standard'
                if seat_tier != primary:
                    remedy = ('Finish the jobs of one tier before switching the rest.' if seat_tier and primary else
                              'Restore readable Pod source and retry. A switch without --whole-seat cannot move this seat.')
                    raise Refused('coordinator_active', detail=(
                        f'Seat objective {row.objective} has tier {seat_tier or "unknown"}, '
                        f'{objective_id} has {primary or "unknown"}. Refusing --whole-seat. {remedy}'))
            if whole_seat and not primary:
                raise Refused('coordinator_active', detail='Restore readable Pod source and retry --whole-seat.')
            hold_reasons, handovers = [], []
            pending = _run_has_pending_work(run_obj)
            if not pending:
                finished_dispatches = _route_switch_finished_dispatches(
                    run_id, run_holder,
                    prove_reports=any(_status_has_pending_work(st) for st in (status, *(st for _, st in seat))),
                    native=native, reasons=hold_reasons, handovers=handovers,
                )
                pending = (hold_reasons[0] if hold_reasons else 'Orca Run work unproved') if finished_dispatches is None else (
                    _route_switch_has_pending_pod_work(wt, status, finished_dispatches, handovers)
                    or _seat_pending_pod_work(seat, finished_dispatches, handovers))
            if pending:
                raise Refused(
                    'coordinator_active',
                    detail=f'Objective {objective_id} or Run {run_id} has pending work ({pending}); refusing --route switch.',
                )

        looks_for_sleeping = (
            bound_tier != 'complex'
            or coordinator_route_tier(holder_route) == 'complex'
            or (_route_reserved_tier(holder_route) == 'complex' and _route_approved_out_of_chain(holder_route))
        )

        if prior_pane is None and explicit_route is None and looks_for_sleeping:
            pre_refusal = _latest_objective_refusal(
                status.get('coordinator_refusals'), objective_id=objective_id, run_id=run_id, handle=run_holder,
            )
            pre_reason = refused_reason if isinstance(refused_reason, str) and refused_reason.strip() else (
                pre_refusal.get('why') if isinstance(pre_refusal, dict) and isinstance(pre_refusal.get('why'), str) else None
            )
            if not (isinstance(pre_reason, str) and pre_reason.strip()):
                _refuse_beside_sleeping_coordinator(wt, run_id=run_id, run_holder=run_holder, native=native)

        if prior_pane is not None and prior_pane.get('other_worktree') and explicit_route is None:
            raise Refused(
                'coordinator_active',
                detail=f'Objective Run {run_id} already has live holder {prior_handle} in another worktree.',
            )

        exited_agy = None
        route_switch_handovers = []
        owner_waits = _owner_wait_ids(w for w in status.get('waits') or () if isinstance(w, dict))
        if (explicit_route is None and prior_pane is not None and run_holder == prior_handle
                and prior_pane.get('agent') == 'antigravity' and not prior_pane.get('booting')):
            exited_agy = _exited_agy_shell(prior_pane['terminal'], native=native)

        # An idle shell may retain an agy activity badge, but a live or booting coordinator still blocks resume.
        if prior_pane is not None and (prior_pane.get('booting') or (not prior_pane['idle'] and exited_agy is None)):
            state_desc = 'booting' if prior_pane.get('booting') else 'still working'
            raise Refused(
                'coordinator_active',
                detail=f'Active coordinator {prior_handle} is {state_desc} in this worktree.',
            )
        # #1284: a pane whose latest output is a usage-limit banner is refused, not idle work to reuse.
        if (explicit_route is None and prior_pane is not None and prior_pane.get('quota_banner')
                and not (isinstance(refused_reason, str) and refused_reason.strip())):
            raise Refused(
                'coordinator_active',
                detail=(f'Coordinator {prior_handle} shows a usage-limit banner ({prior_pane["quota_banner"][:120]}); '
                        'move it with resume --route or leave it to Watch\'s quota fallback.'),
            )

        route_switch = None
        pod_decision = None
        rec_reserved_tier = None
        if explicit_route is not None:
            prior_agent = prior_pane['agent'] if prior_pane is not None else None
            prior_route = prior_pane['route'] if prior_pane is not None else None
            if _route_reserved_tier(prior_route) is None and holder_route is not None and (
                prior_agent is None or holder_route['agent'] == prior_agent
            ):
                prior_route = holder_route
                prior_agent = holder_route['agent']
            if prior_route is None and prior_handle is not None:
                prior_route = _stored_coordinator_receipt_route(wt, prior_handle, **receipt_scope)
            if prior_route is None and run_holder is not None:
                prior_route = _stored_coordinator_receipt_route(wt, run_holder, **receipt_scope)
            reserved_tier = _coordinator_resume_tier(prior_pane, prior_route, bound_tier) or 'standard'
            reserved_chain = COORDINATOR_ROUTES_BY_TIER[reserved_tier]
            in_chain = explicit_route in reserved_chain
            if not in_chain and owner_card is None and clean_words is None:
                route_label = f"{explicit_route['agent']}/{explicit_route['model']}/{explicit_route['effort']}"
                raise Refused(
                    'coordinator_owner_evidence_required',
                    detail=(
                        f'Route {route_label} is outside the {reserved_tier} coordinator chain; '
                        'supply a verified --owner-card oq-... or explicit --words from j3w1.'
                    ),
                )
            if clean_words is not None and _owner_words_target_other_issue(
                clean_words, wt,
                objectives=(objective_id, *(row.objective for row in seat_rows)),
                seat_worktrees=tuple(row.worktree for row in seat_rows),
            ):
                raise Refused(
                    'coordinator_owner_evidence_invalid',
                    detail='Invalid --words value; owner words name only another job.',
                )
            verified_card = None
            if owner_card is not None:
                try:
                    verified_card = _verify_owner_card(
                        owner_card, wt, route=explicit_route, objective=objective_id,
                        owner_card_verifier=owner_card_verifier,
                    )
                except Refused as exc:
                    if exc.code != 'coordinator_owner_card_unverified':
                        raise
                    # #1286: a card about several seats names no single worktree or objective, so it never binds.
                    refs = dict.fromkeys((f'{project}/{wt.name}', f'{project}/{objective_id}'))
                    hint = (f'The route is step {reserved_chain.index(explicit_route) + 1} of the {reserved_tier} chain '
                            'and needs no card: run the switch again without --owner-card.' if in_chain
                            else f'The card reference must be {" or ".join(refs)}. j3w1 must have answered it with '
                                 'an approval; an answer AFK mode gave does not count.')
                    raise Refused(exc.code, detail=f'{exc.detail or ""} {hint}'.strip()) from None
            step_eval, claude_rem = _verify_explicit_route_eligible(
                explicit_route,
                raw_pod_config=raw_pod_config,
                now=now,
                quota_reader=quota_reader,
                claude_reader=claude_reader,
            )
            route_switch = {
                'reason': 'lead_route_switch',
                'in_chain': in_chain,
                'reserved_tier': reserved_tier,
                'lead_run': lead_run,
            }
            if verified_card is not None:
                route_switch['owner_card'] = verified_card
            elif clean_words is not None:
                route_switch['owner_words'] = clean_words
            selected_route = dict(explicit_route)
            step_index = next(
                (idx + 1 for idx, item in enumerate(reserved_chain) if item == selected_route),
                None,
            )
            selection = {
                'ok': True,
                'code': 'ok',
                'selected': dict(selected_route),
                'step_index': step_index,
                'fallback': False,
                'lead_route_switch': True,
                'in_chain': in_chain,
                'reserved_tier': reserved_tier,
                'steps': [step_eval],
                'skips': [],
                'claude_weekly_remaining': claude_rem,
            }
            handoff_reason = 'lead_route_switch'
            clean_reason = None
            pod_decision = _coordinator_route_switch_decision(selected_route, route_switch)
        else:
            if prior_pane is not None:
                refusal_handle = prior_handle if (run_holder is None or prior_handle == run_holder) else None
            else:
                refusal_handle = run_holder
            refusal_entry = _latest_objective_refusal(
                status.get('coordinator_refusals'), objective_id=objective_id, run_id=run_id, handle=refusal_handle,
            )
            explicit_reason = refused_reason if isinstance(refused_reason, str) and refused_reason.strip() else None
            pod_reason = (
                refusal_entry.get('why')
                if isinstance(refusal_entry, dict) and isinstance(refusal_entry.get('why'), str) and refusal_entry.get('why').strip()
                else None
            )
            explicit_full = sanitize(' '.join(explicit_reason.split()))[0][:1024] if explicit_reason else None
            pod_full = sanitize(' '.join(pod_reason.split()))[0][:1024] if pod_reason else None
            explicit_clean = explicit_full[:240] if explicit_full else None
            pod_clean = pod_full[:240] if pod_full else None

            prior_agent = prior_pane['agent'] if prior_pane is not None else None
            prior_route = prior_pane['route'] if prior_pane is not None else None
            if (not explicit_reason and refusal_entry is None
                    and _route_reserved_tier(prior_route) is None and holder_route is not None
                    and (prior_agent is None or holder_route['agent'] == prior_agent)
            ):
                prior_route = holder_route
                prior_agent = holder_route['agent']
            recorded_source = 'Live coordinator pane' if prior_agent is not None else None
            holder_corroborated = prior_agent is not None

            if prior_agent is None and isinstance(refusal_entry, dict):
                ref_term = refusal_entry.get('terminal')
                stored_ref_route = _stored_coordinator_receipt_route(wt, ref_term, **receipt_scope)
                if stored_ref_route is not None:
                    prior_route = stored_ref_route
                    prior_agent = stored_ref_route['agent']
                    recorded_source = 'Stored coordinator receipt'
                    holder_corroborated = True
                else:
                    prior_agent = _stored_coordinator_receipt_agent(wt, ref_term)
                    if prior_agent is not None:
                        recorded_source = 'Stored coordinator receipt'
                        holder_corroborated = True
                if prior_agent is None:
                    raw_entry_agent = refusal_entry.get('agent') or (
                        refusal_entry['route'].get('agent') if isinstance(refusal_entry.get('route'), dict) else None
                    )
                    if isinstance(raw_entry_agent, str) and raw_entry_agent.strip():
                        norm_agent = om_agents.normalize(raw_entry_agent.strip())
                        if om_agents.is_agent(norm_agent):
                            prior_agent = norm_agent
                            recorded_source = 'Recorded coordinator refusal'
                            holder_corroborated = True
            if prior_agent is None and refusal_handle is not None:
                stored_holder_route = _stored_coordinator_receipt_route(wt, refusal_handle, **receipt_scope)
                if stored_holder_route is not None:
                    prior_route = stored_holder_route
                    prior_agent = stored_holder_route['agent']
                    recorded_source = 'Stored coordinator receipt'
                    holder_corroborated = True
                else:
                    prior_agent = _stored_coordinator_receipt_agent(wt, refusal_handle)
                    if prior_agent is not None:
                        recorded_source = 'Stored coordinator receipt'
                        holder_corroborated = True
            if prior_agent is None and prior_route is None:
                latest_route = _latest_stored_coordinator_receipt_route(wt)
                if latest_route is not None:
                    prior_route = dict(latest_route)
                    prior_agent = latest_route['agent']
                    recorded_source = 'Stored coordinator receipt'

            if prior_agent is not None and explicit_refused_agent is not None and prior_agent != explicit_refused_agent:
                raise Refused(
                    'coordinator_refused_provider_mismatch',
                    detail=f'{recorded_source or "Stored coordinator receipt"} is {prior_agent}, contradicting --refused-agent {explicit_refused_agent}.',
                )
            if prior_agent is None and explicit_refused_agent is not None:
                prior_agent = explicit_refused_agent

            full_reason = None
            clean_reason = None
            refusal_kind = None
            if explicit_full is not None:
                full_reason = explicit_full
                clean_reason = explicit_clean
                refusal_kind = qh.classify_coordinator_refusal(full_reason)
                if refusal_kind is None:
                    raise Refused(
                        'coordinator_non_quota_failure',
                        detail=f'Last coordinator refusal is neither provider quota loss nor a supported content refusal: {clean_reason}',
                    )
            elif pod_full is not None and qh.is_quota_refusal(pod_full):
                full_reason = pod_full
                clean_reason = pod_clean
                refusal_kind = 'quota_refusal'
            elif (prior_pane is None and run_id is not None and run_holder is not None
                    and pod_full is not None and qh.is_content_refusal(pod_full)):
                # Absent/vanished pane with exact verified Pod coordinator_refusals record scoped to (objective, run, run_holder).
                full_reason = pod_full
                clean_reason = pod_clean
                refusal_kind = 'content_refusal'
            else:
                # Assess qualifying live rendered screen independently of Pod coordinator_refusals prose (R1/R2).
                if (prior_pane is not None and prior_handle is not None
                        and run_id is not None and prior_pane.get('is_holder') is True
                        and prior_agent is not None and qh.has_content_refusal_banners(prior_agent)):
                    term_identity = (
                        prior_pane['terminal'].get('agentIdentity')
                        if isinstance(prior_pane.get('terminal'), dict) else None
                    )
                    norm_term_agent = (
                        om_agents.normalize(term_identity.strip())
                        if isinstance(term_identity, str) and term_identity.strip() else None
                    )
                    if norm_term_agent is None or not om_agents.is_agent(norm_term_agent) or norm_term_agent == prior_agent:
                        screen_text = prior_pane.get('screen_text')
                        if not isinstance(screen_text, str):
                            screen_text = _read_terminal_screen_text(prior_handle, native=native)
                        verdict = qh.verify_coordinator_content_refusal(prior_agent, screen_text=screen_text, worktree=wt)
                        if verdict.get('status') == 'confirmed':
                            full_reason = sanitize(' '.join(verdict['reason'].split()))[0][:1024]
                            clean_reason = full_reason[:240]
                            refusal_kind = 'content_refusal'
                        elif verdict.get('status') == 'unproved':
                            raise Refused(
                                'coordinator_content_refusal_unproved',
                                detail=_content_refusal_unproved_detail(prior_handle, verdict.get('reason')),
                            )
                if refusal_kind is None and pod_clean is not None:
                    raise Refused(
                        'coordinator_non_quota_failure',
                        detail=f'Last coordinator refusal is neither provider quota loss nor a supported content refusal: {pod_clean}',
                    )

            if full_reason is not None:
                inferred_agent = (
                    qh.content_refusal_provider(full_reason)
                    if refusal_kind == 'content_refusal'
                    else _infer_refusal_reason_provider(full_reason)
                )
                if refusal_kind == 'content_refusal' and prior_pane is None:
                    # Require corroborating current Pod coordinator_refusals evidence scoped to (objective, run, run_holder),
                    # even when --refused-reason / --refused-agent are passed explicitly.
                    if (run_id is None or run_holder is None or not isinstance(refusal_entry, dict)
                            or pod_full is None or not qh.is_content_refusal(pod_full)
                            or qh.content_refusal_provider(pod_full) != inferred_agent):
                        raise Refused(
                            'coordinator_content_refusal_unproved',
                            detail='Absent-pane content-refusal resume requires a current Pod coordinator_refusals record scoped to the open objective, Run, and Run holder.',
                        )
                    if not holder_corroborated:
                        raise Refused(
                            'coordinator_refused_provider_unknown',
                            detail='Absent-pane content refusal requires a corroborating stored coordinator receipt or refusal provider bound to the refused holder.',
                        )
                if inferred_agent is not None and prior_agent is not None and inferred_agent != prior_agent:
                    raise Refused(
                        'coordinator_refused_provider_mismatch',
                        detail=f'{recorded_source or "Stored coordinator receipt"} is {prior_agent}, contradicting refusal reason for {inferred_agent}.',
                    )
                if prior_agent is None:
                    kind_label = 'Content refusal' if refusal_kind == 'content_refusal' else 'Quota refusal'
                    raise Refused(
                        'coordinator_refused_provider_unknown',
                        detail=f'{kind_label} was recorded, but the refused coordinator provider could not be identified; refusing to restart step 1 silently.',
                    )
                refused_agents = (prior_agent,)
                handoff_reason = refusal_kind
            else:
                refused_agents = ()
                refusal_kind = None
                handoff_reason = 'idle_resume' if prior_pane is not None else 'fresh_resume'

            rec_reserved_tier = _coordinator_resume_tier(prior_pane, prior_route, bound_tier)
            selection = select_coordinator_recovery_route(
                prior_route,
                reserved_tier=rec_reserved_tier,
                refused_agents=refused_agents,
                refusal_kind=refusal_kind,
                now=now,
                pod_config_reader=pod_config_reader,
                quota_reader=quota_reader,
                claude_reader=claude_reader,
            )
            selected_route = selection['selected']
            if handoff_reason in ('quota_refusal', 'content_refusal') and selected_route['agent'] in refused_agents:
                raise Refused(
                    'coordinator_no_eligible_route',
                    detail=f'Refusing to restart refused provider {selected_route["agent"]}.',
                )
        resume_cmd = f'pod resume --objective {objective_id}'

        if (prior_pane is not None and exited_agy is None and handoff_reason == 'idle_resume'
                and (prior_route == selected_route
                     or (prior_route is None and prior_pane.get('agent') == selected_route['agent']))):
            _close_old_coordinator_tabs(wt, project, functools.partial(_local_call, native), beside=prior_pane['terminal'])
            closed_bare_shells = (
                _close_stale_bare_shells(wt, bare_shells, keep_handles={prior_handle}, native=native)
                if cleanup_bare_shells and bare_shells else []
            )
            already_adopted = _is_coordinator_adopted(wt, prior_pane['terminal'], objective_id)
            needs_resume_prompt = (
                False if already_adopted
                else bool(prior_pane.get('restored') or (run_holder != prior_handle))
            )
            prompt_sent = False
            if needs_resume_prompt and send_prompt:
                prompt_text = _coordinator_resume_prompt(
                    objective_id, selected_route, selection,
                    prior_route=prior_route or selected_route, handoff_reason=handoff_reason,
                    run_id=run_id, handover_commands=recorded_route_switch_handovers(wt, objective_id, run_id),
                )
                prompt_sent, _ = _send_coordinator_prompt(
                    prior_handle, prompt_text + _owner_wait_note(owner_waits), agent=selected_route['agent'], native=native,
                    dismiss_agy_notice=False,
                )
                if not prompt_sent:
                    return {
                        'ok': False,
                        'confirmed': False,
                        'receipt_verified': prior_pane.get('receipt') is not None,
                        'action': 'reuse_unconfirmed', 'owner_waits': owner_waits,
                        'code': 'coordinator_resume_unconfirmed',
                        'detail': f'Restored coordinator pane {prior_handle} did not accept pod resume --objective {objective_id}.',
                        'reused': False,
                        'worktree': str(wt),
                        'objective': objective_id,
                        'run': run_id,
                        'route': dict(selected_route),
                        'prior_route': dict(prior_route) if isinstance(prior_route, dict) else dict(selected_route),
                        'prior_terminal': prior_handle,
                        'handoff_reason': handoff_reason,
                        'refusal_reason': None,
                        'selection': selection,
                        'terminal': dict(prior_pane['terminal']),
                        'resume_command': resume_cmd,
                        'prompt_sent': False,
                        'closed_bare_shells': closed_bare_shells,
                        'exception_card': None,
                    }
                _record_coordinator_adoption(
                    wt, prior_pane['terminal'], objective_id, selected_route, run=run_id,
                    lead_run=recorded_lead_run(wt, run_holder or prior_handle, objective_id=objective_id, run_id=run_id))
            return {
                'ok': True,
                'confirmed': True,
                'receipt_verified': prior_pane.get('receipt') is not None,
                'action': 'reuse_restored' if needs_resume_prompt else 'reuse_idle',
                'reused': True, 'owner_waits': owner_waits,
                'worktree': str(wt),
                'objective': objective_id,
                'run': run_id,
                'route': dict(selected_route),
                'prior_route': dict(prior_route) if isinstance(prior_route, dict) else dict(selected_route),
                'prior_terminal': prior_handle,
                'handoff_reason': handoff_reason,
                'refusal_reason': None,
                'selection': selection,
                'terminal': dict(prior_pane['terminal']),
                'resume_command': resume_cmd,
                'prompt_sent': prompt_sent,
                'closed_bare_shells': closed_bare_shells,
                'exception_card': None,
            }

        executable = agent_executable(selected_route['agent'])
        if handoff_reason == 'lead_route_switch':
            _preflight_route_switch_launch(launch_wt, selected_route, executable=executable, native=native)
        elif selected_route['agent'] == 'antigravity':
            _preflight_coordinator_agy(wt, executable)

        if prior_pane is not None:
            close_status_reader = (
                pod_status_reader
                if callable(pod_status_reader)
                else (lambda w: _read_worktree_pod_status(
                    w, objective=objective_id, timeout=COORDINATOR_RESUME_POD_STATUS_TIMEOUT,
                ))
            )
            _close_old_coordinator_tabs(launch_wt, project, functools.partial(_local_call, native),
                                        beside=prior_pane['terminal'])
            if exited_agy is not None:
                _recheck_open_objective_at_close(
                    wt, objective_id, expected_run=run_id, status_reader=close_status_reader,
                )
                still_exited = False
                try:
                    fresh_holder = _run_coordinator_holder(run_id, native=native, raise_on_error=True)
                    shown = _local_call(native, 'terminal', 'show', '--terminal', prior_handle,
                                        timeout=COORDINATOR_RECEIPT_CALL_TIMEOUT)
                    fresh_term = shown.get('terminal') if isinstance(shown, dict) else None
                    still_exited = (
                        fresh_holder == prior_handle and coordinator_terminal_binding(fresh_term) == exited_agy[0]
                        and _read_active_coordinator_handoff(wt, fresh_term) is None
                        and _read_booting_coordinator_receipt(wt, fresh_term, prior_pane.get('placement')) is None
                        and _exited_agy_shell(fresh_term, native=native) == exited_agy
                        and _single_startup_pane(native, fresh_term)
                    )
                except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
                    pass
                if not still_exited:
                    raise Refused('coordinator_active', detail=f'Prior shell {prior_handle} could not be re-verified before close.')
            elif handoff_reason == 'lead_route_switch':
                route_switch_handovers = _verify_route_switch_close_boundary(
                    wt, objective_id, prior_pane,
                    run_id=run_id, run_holder=run_holder, run_pane_key=run_pane_key,
                    status_reader=close_status_reader, native=native,
                    seat_rows=seat_rows, seat_status_reader=pod_status_reader, whole_seat=whole_seat, owner_waits=owner_waits,
                ) or []
            elif handoff_reason == 'content_refusal':
                proof = _verify_content_refusal_close_boundary(
                    wt, prior_handle, expected_agent=prior_agent, run_id=run_id, native=native,
                )
                _recheck_open_objective_at_close(
                    wt, objective_id, expected_run=run_id, status_reader=close_status_reader,
                )
                _verify_content_refusal_close_boundary(
                    wt, prior_handle, expected_agent=prior_agent, run_id=run_id,
                    expected_proof=proof, native=native,
                )
            try:
                _local_call(native, 'terminal', 'close', '--terminal', prior_handle,
                            timeout=COORDINATOR_RECEIPT_CALL_TIMEOUT)
            except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired) as exc:
                raise Refused(
                    'coordinator_replace_failed',
                    detail=f'Failed to close prior coordinator pane {prior_handle}: {type(exc).__name__}',
                ) from None

        from om_roles_thin import coordinator_route_tier
        launch_reserved_tier = (
            rec_reserved_tier
            if (route_switch is None and rec_reserved_tier in ('standard', 'complex')
                and rec_reserved_tier != coordinator_route_tier(selected_route))
            else None
        )
        # What a lead needs when a whole-seat move stops after the old pane closed (#1286).
        seat_fields, seat_note = {}, ''
        if whole_seat:
            seat_targets = [(objective_id, wt), *((row.objective, row.worktree) for row in seat_rows)]
            seat_commands = {oid: recorded_route_switch_handovers(path, oid, run_id) for oid, path in seat_targets}
            seat_fields = {
                'seat_objectives': [row.objective for row in seat_rows],
                'seat_prompt': _coordinator_seat_resume_prompt(
                    [oid for oid, _ in seat_targets], selected_route, route_switch,
                    run_id=run_id, prior_route=prior_route, handovers=route_switch_handovers,
                    handover_commands=seat_commands,
                ) + _owner_wait_note(owner_waits),
            }
            seat_note = (f' The seat holds {", ".join(oid for oid, _ in seat_targets)}; a plain resume names only one, '
                         f'so resume {objective_id} and tell its coordinator to run pod resume --objective ID for each.')
            # A plain resume repeats the saved handover of its own objective only. One line each, ending with the
            # command: anything after it would become part of the file name it removes.
            seat_note += ''.join(f'\nFor {oid}: {_route_switch_handover_record_line(seat_commands[oid])}'
                                 for oid, _ in seat_targets[1:] if seat_commands[oid])
        try:
            launched = _launch_coordinator_pane(
                launch_wt, selected_route, executable=executable, exception_card=None,
                route_switch=route_switch, reserved_tier=launch_reserved_tier,
                objective=objective_id, run=run_id,
                lead_run=recorded_lead_run(wt, run_holder or prior_handle, objective_id=objective_id, run_id=run_id),
                native=native, preflight_agy=False,
            )
        except (Refused, OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
            if prior_pane is not None:
                if not isinstance(exc, Refused):
                    # Orca's own errors: it may have opened the tab although its reply was lost.
                    exc = Refused('coordinator_launch_unproved', detail=(
                        f'Orca did not confirm the new tab ({type(exc).__name__}); look for it before starting another.'))
                prior_note = f'Prior coordinator pane {prior_handle} was closed before replacement launch failed'
                extra = f': {exc.detail}' if exc.detail else f' ({exc.code}).'
                if route_switch_handovers:
                    extra += (' Handed-over work is saved for the next resume: '
                              + '; '.join(_route_switch_handover_label(item) for item in route_switch_handovers) + '.')
                extra += (f' {shared_run_warning}' if shared_run_warning else '') + seat_note
                raise Refused(exc.code, detail=prior_note + extra) from None
            raise

        new_binding = launched['terminal']
        new_handle = new_binding['handle']
        wait_budget_ms = max(0, int(wait_ms)) if wait_ms is not None else COORDINATOR_RESUME_WAIT_MS
        confirm_deadline = time.monotonic() + (
            max(COORDINATOR_RECEIPT_TIMEOUT, wait_budget_ms / 1000.0 + COORDINATOR_RECEIPT_TIMEOUT)
            if wait_budget_ms > 0 else COORDINATOR_RECEIPT_TIMEOUT
        )
        wait_satisfied = False
        wait_reason = None
        if wait_budget_ms > 0:
            wait_call_timeout = min(
                max(COORDINATOR_RECEIPT_CALL_TIMEOUT, wait_budget_ms / 1000.0 + 5.0),
                max(0.001, confirm_deadline - time.monotonic()),
            )
            try:
                waited = _local_call(
                    native, 'terminal', 'wait', '--terminal', new_handle, '--for', 'tui-idle',
                    '--timeout-ms', str(wait_budget_ms),
                    timeout=wait_call_timeout,
                )
                wait_row = waited.get('wait') if isinstance(waited, dict) else None
                if isinstance(wait_row, dict) and wait_row.get('satisfied') is True and not wait_row.get('blockedReason'):
                    wait_satisfied = True
                else:
                    wait_reason = (
                        str(wait_row.get('blockedReason'))
                        if isinstance(wait_row, dict) and wait_row.get('blockedReason')
                        else 'tui_idle_not_reached'
                    )
            except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired) as exc:
                wait_reason = f'tui_wait_{type(exc).__name__}'

        verified_receipt, receipt_error = _verify_coordinator_replacement(
            launch_wt, new_binding, selected_route, native=native, deadline=confirm_deadline,
            expected_route_switch=route_switch, expected_reserved_tier=launch_reserved_tier,
        )
        route_switch_fields = (
            {
                'route_switch': dict(route_switch),
                'owner_card': route_switch.get('owner_card'),
                'owner_words': route_switch.get('owner_words'),
                'pod_decision': pod_decision,
                **({'warning': shared_run_warning} if shared_run_warning else {}),
            }
            if route_switch is not None else {}
        )
        route_switch_fields['owner_waits'] = owner_waits
        if verified_receipt is None:
            reason_parts = [p for p in (receipt_error, wait_reason) if p]
            detail = (
                f'Replacement pane {new_handle} did not publish a verified live receipt '
                f'({", ".join(reason_parts) or "unverified"}); retained pane without sending pod resume.'
                + (' Send it seat_prompt from this result once it is ready.' if whole_seat else '')
            )
            return {
                **launched,
                **route_switch_fields,
                **seat_fields,
                'ok': False,
                'confirmed': False,
                'receipt_verified': False,
                'action': 'resume_unconfirmed',
                'code': 'coordinator_resume_unconfirmed',
                'reason': receipt_error or 'receipt_missing',
                'wait_reason': wait_reason,
                'detail': detail,
                'objective': objective_id,
                'run': run_id,
                'prior_route': dict(prior_route) if isinstance(prior_route, dict) else None,
                'prior_terminal': prior_handle,
                'handoff_reason': handoff_reason,
                'refusal_reason': clean_reason,
                'selection': selection,
                'resume_command': resume_cmd,
                'prompt_sent': False,
                'closed_bare_shells': [],
            }

        verified_receipt = _capture_and_persist_codex_coordinator_session(
            launch_wt, new_binding, dict(selected_route), verified_receipt,
            native=native, deadline=confirm_deadline, objective=objective_id, run=run_id,
        )

        prompt_sent = False
        prompt_error = None
        if (send_prompt and wait_budget_ms > 0 and wait_reason == 'tui_idle_not_reached'
                and selected_route['agent'] in ('antigravity', 'agy')):
            recover_deadline = max(confirm_deadline, time.monotonic() + COORDINATOR_RECEIPT_TIMEOUT)
            recovered, recover_err, _ = _recover_agy_startup_tui_idle(
                new_handle, native=native, deadline=recover_deadline, wait_budget_ms=wait_budget_ms,
            )
            if recovered:
                wait_satisfied = True
                wait_reason = None
            elif recover_err is not None:
                prompt_error = recover_err
        if send_prompt and wait_satisfied:
            prompt_text = (
                seat_fields['seat_prompt'] if whole_seat else _coordinator_resume_prompt(
                    objective_id, selected_route, selection,
                    prior_route=prior_route, handoff_reason=handoff_reason, refusal_reason=clean_reason,
                    run_id=run_id, route_switch=route_switch, handovers=route_switch_handovers,
                    handover_commands=recorded_route_switch_handovers(wt, objective_id, run_id),
                ) + _owner_wait_note(owner_waits)
            )
            prompt_deadline = max(confirm_deadline, time.monotonic() + COORDINATOR_PROMPT_SUBMIT_TIMEOUT)
            prompt_sent, prompt_error = _send_coordinator_prompt(
                new_handle, prompt_text, agent=selected_route['agent'], native=native, deadline=prompt_deadline,
            )

        closed_bare_shells = (
            _close_stale_bare_shells(wt, bare_shells, keep_handles={new_handle}, native=native)
            if cleanup_bare_shells and bare_shells else []
        )

        if send_prompt and not prompt_sent:
            reason_note = prompt_error or wait_reason
            fail_code = (
                prompt_error if prompt_error in COORDINATOR_PROMPT_DISTINCT_CODES
                else 'coordinator_prompt_unconfirmed'
            )
            detail = (
                f'Replacement pane {new_handle} published a verified live receipt, '
                f'but delivering pod resume --objective {objective_id} was not confirmed'
                + (f' ({reason_note})' if reason_note else '')
                + '; retained pane for diagnosis.'
                + (' If it did not take the prompt, send it seat_prompt from this result.' if whole_seat else '')
            )
            return {
                **launched,
                **route_switch_fields,
                **seat_fields,
                'ok': False,
                'confirmed': True,
                'receipt_verified': True,
                'action': 'prompt_not_taken' if fail_code == 'prompt_not_taken' else 'prompt_unconfirmed',
                'code': fail_code,
                'reason': prompt_error or wait_reason or 'prompt_unconfirmed',
                'wait_reason': wait_reason,
                'detail': detail,
                'objective': objective_id,
                'run': run_id,
                'prior_route': dict(prior_route) if isinstance(prior_route, dict) else None,
                'prior_terminal': prior_handle,
                'handoff_reason': handoff_reason,
                'refusal_reason': clean_reason,
                'selection': selection,
                'resume_command': resume_cmd,
                'prompt_sent': False,
                'closed_bare_shells': closed_bare_shells,
            }

        return {
            **launched,
            **route_switch_fields,
            **(seat_fields if not prompt_sent else {}),
            'ok': True,
            'confirmed': True,
            'receipt_verified': True,
            'action': 'resumed',
            'objective': objective_id,
            'seat_objectives': [row.objective for row in seat_rows],
            'run': run_id,
            'prior_route': dict(prior_route) if isinstance(prior_route, dict) else None,
            'prior_terminal': prior_handle,
            'handoff_reason': handoff_reason,
            'refusal_reason': clean_reason,
            'selection': selection,
            'resume_command': resume_cmd,
            'prompt_sent': prompt_sent,
            'closed_bare_shells': closed_bare_shells,
        }


def _orca_caller(adapter, runtime):
    """An adapter as this module's `native(*words, timeout=…)`: results of this runtime only, its changes marked as writes."""
    from om_admin_fam_pod import _reply_runtime
    from om_orca_names import MetadataError

    writes = {('terminal', verb) for verb in ('create', 'send', 'close', 'rename')} | {('worktree', 'set')}

    def call(*words, timeout=COORDINATOR_RECEIPT_CALL_TIMEOUT):
        reply = adapter.orca(*words, '--environment', 'local', write=words[:2] in writes, timeout=timeout)
        reply = reply if isinstance(reply, dict) else {}
        if reply.get('ok') is True and _reply_runtime(reply) == runtime and isinstance(reply.get('result'), dict):
            return reply['result']
        if reply.get('ok') is not True and reply.get('outage') is False:
            raise MetadataError(str(reply.get('message') or 'Orca refused.'), reply.get('code'))
        raise OrcaUnanswered('Orca did not answer ' + ' '.join(words[:2]) + ' on this runtime.')

    return call


def _hold_seat(code, message):
    from om_roles_thin import RoleProblem

    return RoleProblem('held', code, message)


def _coordinator_receipts(worktree, suffix):
    """Every status record of this kind in the worktree as (path, record); an unreadable one has the record None."""
    from om_roles_thin import read_status_file

    folder = coordinator_status_path(worktree, 'term_any').parent
    rows = []
    for path in sorted(folder.glob('*' + suffix)) if folder.is_dir() else ():
        try:
            rows.append((path, read_status_file(path)))
        except FileNotFoundError:
            continue
        except (OSError, ValueError, RecursionError):
            rows.append((path, None))
    return rows


def recorded_lead_run(worktree, handle, *, objective_id, run_id):
    """The lead Run on this one pane's own launch receipt or adoption marker, or None.

    Another pane's record may be an earlier job's, so none is consulted."""
    from om_roles_thin import read_status_file

    def read(path_of):
        try:
            return read_status_file(path_of(worktree, handle))
        except (OSError, ValueError, KeyError, TypeError, Refused, RecursionError):
            return None

    record = read(coordinator_status_path)
    if (_valid_coordinator_record(record) and record.get('lead_run') and record['terminal']['handle'] == handle
            and record['terminal']['worktreePath'] == str(worktree)
            and record.get('objective') == objective_id and record.get('run') in (None, run_id)):
        return record['lead_run']
    marker = read(coordinator_adopted_path)
    seat = {'worktree': str(worktree), 'handle': handle, 'objective': objective_id, 'run': run_id}
    if (isinstance(marker, dict) and all(marker.get(key) == value for key, value in seat.items())
            and _valid_coordinator_run(marker.get('lead_run'))):
        return marker['lead_run']
    return None


def _find_coordinator_receipt(worktree, *, objective_id, run_id, live_handle=None, run_holder=None,
                              former=None, sealed_source=None):
    """This objective's own launch receipt, or a hold. Nothing is ever chosen for being the newest.

    A receipt is the seat's own when it names exactly this objective and Run. One that leaves either out (a first run,
    or a launch before receipts carried them) is the seat's own only on the exact live pane or the pane the Run names.
    Those two panes also decide between several receipts; otherwise all of them must agree on the conversation.
    Recovery may also use one exact sealed receipt when no live pane or Run holder exists.
    `former` collects the terminal of every own receipt: a start that never got the Run leaves it with an older one."""
    own, legacy, unread = {}, {}, []
    decisive = [handle for handle in (live_handle, run_holder) if handle]
    paths = {coordinator_status_path(worktree, handle): handle for handle in decisive}
    for path, record in _coordinator_receipts(worktree, '.coordinator'):
        if not _valid_coordinator_record(record) or record['terminal']['worktreePath'] != str(worktree):
            unread.append(path)
            continue
        handle = record['terminal']['handle']
        bound = (record.get('objective'), record.get('run'))
        if handle == run_holder and bound[1] in (None, run_id):
            own[handle] = record        # The Run itself names this tab, whichever of its jobs it was started for.
        elif any(value not in (None, wanted) for value, wanted in zip(bound, (objective_id, run_id))):
            if path in paths:
                raise _hold_seat('coordinator_receipt_foreign',
                                 f'The launch receipt of {handle} belongs to another objective or Run.')
        elif None not in bound or path in paths:
            own[handle] = record
        elif sealed_source and not decisive and path == coordinator_status_path(worktree, handle):
            legacy[handle] = record
    for path, handle in paths.items():
        if path in unread:
            raise _hold_seat('coordinator_receipt_unproved', f'The launch receipt of {handle} cannot be read.')
    if not own and not unread and legacy:
        sealed = {}
        for entry in _sealed_coordinator_entries(worktree, objective_id=objective_id, run_id=run_id):
            source = entry['binding']['objective']
            handle = entry.get('handle')
            record = legacy.get(handle)
            if ((source['repository'], source['branch']) == sealed_source and record
                    and entry.get('incarnation') == record['terminal']['incarnationId']
                    and all(entry.get(key) == value for key, value in record['route'].items())):
                sealed[(handle, entry['session'])] = record
        if len(sealed) == 1:
            (handle, session), record = next(iter(sealed.items()))
            if record.get('provider_session') in (None, session):
                own[handle] = dict(record, provider_session=session)
    if former is not None:
        former.extend(record['terminal'] for record in own.values())
    for handle in decisive:
        if handle in own:
            return own[handle]
    if unread or not own:
        raise _hold_seat('coordinator_receipt_unproved', (
            f'{len(unread)} launch receipt(s) in this worktree cannot be read, so its own is not proved.' if unread else
            'No launch receipt names this objective and Run, or the pane that Run names.'))
    if len({(record.get('provider_session'), json.dumps(record['route'], sort_keys=True)) for record in own.values()}) > 1:
        raise _hold_seat('coordinator_receipt_ambiguous',
                         'Several launch receipts of this objective name different conversations or routes.')
    return next(iter(own.values()))


def _sealed_coordinator_entries(worktree, *, objective_id, run_id):
    """Sealed restart captures for an exact open coordinator objective and Run."""
    import om_orca_resume as resume

    return (
        item for manifest in resume._manifests(resume.root_folder())
        for item in manifest.get('entries') or ()
        if resume.coordinator_binding(item) and item['worktree'] == str(worktree)
        and (item['binding']['objective']['objective'], item['binding']['run']) == (objective_id, run_id)
        and isinstance(item.get('session'), str) and UUID.fullmatch(item['session'])
    )


def _sealed_coordinator_sessions(worktree, *, objective_id, run_id, handle):
    """The sessions that sealed restart captures hold for exactly this terminal."""
    return {
        entry['session'] for entry in _sealed_coordinator_entries(worktree, objective_id=objective_id, run_id=run_id)
        if handle in (entry.get('handle'), entry.get('recovered_handle'))
    }


def _saved_codex_coordinator_sessions(worktree, route, tabs, *, worktree_id=None):
    """Codex session UUIDs Orca saved for these exact panes, only when Orca's saved layout still places each tab in this worktree."""
    import om_orca_status_prune as saved
    from om_roles_thin import _retained_session_file

    if route.get('agent') != 'codex':
        return set()
    try:
        snapshot = saved.owner_saved_panes()
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return set()
    saved_tabs = snapshot.get('tabs') if isinstance(snapshot, dict) else None
    conversations = snapshot.get('conversations') if isinstance(snapshot, dict) else None
    if not isinstance(saved_tabs, dict) or not isinstance(conversations, dict):
        return set()
    found = set()
    for tab in tabs:
        if not isinstance(tab, dict):
            continue
        tab_id, leaf_id = tab.get('tabId'), tab.get('leafId')
        if not (isinstance(tab_id, str) and tab_id and isinstance(leaf_id, str) and leaf_id):
            continue
        expected_wt = worktree_id or tab.get('worktreeId')
        if not (isinstance(expected_wt, str) and expected_wt):
            continue
        if tab.get('worktreeId') and tab['worktreeId'] != expected_wt:
            continue
        entry = saved_tabs.get(tab_id)
        if (not isinstance(entry, (list, tuple)) or len(entry) < 2
                or entry[0] != expected_wt
                or not isinstance(entry[1], (list, tuple)) or leaf_id not in entry[1]):
            continue
        candidate = conversations.get(f'{tab_id}:{leaf_id}')
        if (isinstance(candidate, str) and UUID.fullmatch(candidate)
                and _retained_session_file(candidate, {'worktree': str(worktree)}, route)):
            found.add(candidate)
    return found


def _live_coordinator_session(adapter, runtime, pane, route, *, proc):
    """The conversation the provider in this pane is on, from its own record, command line or footer, or a hold."""
    from om_orca_restart import _current_claude_session, _session
    from om_roles_thin import _rebind_read, _reopened_provider, codex_footer, complete_display_screen

    meta = dict(coordinator_terminal_binding(pane), agentIdentity=pane.get('agentIdentity'),
                executionHostId=pane.get('executionHostId'))
    process, argv = _reopened_provider(meta, role='coordinator', allow_unfenced=True, proc=proc)
    seen = {_session(route['agent'], argv)}
    if route['agent'] == 'claude':
        seen.add(_current_claude_session(process, pane['worktreePath']))
    else:
        frame = _rebind_read(adapter, 'terminal', 'read', '--terminal', pane['handle'], '--screen', '--limit', '2000',
                             runtime=runtime)[0].get('terminal')
        if complete_display_screen(frame, pane['handle'], allow_draft=True):
            shown, session = codex_footer(frame['tail'][-100:])
            if shown not in (None, route):
                raise _hold_seat('route_mismatch', 'The live coordinator runs another route than its receipt names.')
            seen.add(session)
    seen.discard(None)
    if len(seen) != 1:
        raise _hold_seat('session_mismatch' if seen else 'coordinator_session_unproved',
                         'The live coordinator does not prove one provider session.')
    return seen.pop()


def sealed_coordinator_evidence(native, *, proc=pathlib.Path('/proc'), diagnostics=None, strict=False) -> dict:
    """What each open objective's live coordinator is now, for the manifest of a coming restart: {its terminal: entry}.

    An entry joins the objective Pod has open, the live pane its Run names, that pane's own launch receipt and the one
    conversation its provider proves. Receipts from before they named a session have no other proof once Orca restarts.
    One Run is one entry, however many jobs it holds, for the job and folder that the recovery will name it by.
    This only reads, and a coordinator without the whole join is left out. While it runs, `diagnostics` names every
    seat as not read, so a read that is cut off still says whom it left out. With several jobs, or when `strict`, a launch
    record of a job that the Run does not hold, or a second live tab that may claim the Run, leaves the seat out."""
    import collections

    import om_core as c
    import om_orca_resume as resume
    import om_pod_reads
    import om_seat_report as sr
    from om_admin_fam_pod import terminal_inventory_snapshot, worktree_inventory_snapshot
    from om_roles_thin import RoleProblem, _reopened_provider

    guard = sr._NativeGuard(native)
    all_rows = [row for row in guard.pod_objectives()
                if not (isinstance(row.repository, str) and om_pod_reads.FOLDER_NAMESPACE.fullmatch(row.repository))]
    rows, skipped = [], {}

    def seat_key(row):
        repo = row.repository if isinstance(row.repository, str) and row.repository else None
        obj = row.objective if isinstance(row.objective, str) and row.objective else None
        return f'{repo}:{obj}' if repo and obj else obj or repo or f'unreadable-{len(skipped) + 1}'

    def record_skip(row, reason):
        key = seat_key(row)
        if key in skipped:
            key = f'{key}#{len(skipped) + 1}'
        skipped[key] = reason

    for row in all_rows:
        if row.problem is not None:
            record_skip(row, f'problem:{row.problem}')
        else:
            rows.append(row)
    if not rows:
        if diagnostics is not None:
            if skipped:
                diagnostics.update(status='empty', reason='objectives_unreadable', open=len(all_rows),
                                   captured=0, skipped=skipped)
            else:
                diagnostics.update(status='empty', reason='no_open_objectives', open=0, captured=0)
        return {}
    if diagnostics is not None:
        diagnostics.update(status='empty', reason='unfinished', open=len(all_rows), captured=0,
                           skipped={**skipped, **{seat_key(row): 'not_read' for row in rows}})
    listed, runtime, _ = terminal_inventory_snapshot(guard)
    workers = sr._active_workers_by_handle(guard, runtime)[0] if listed is not None else None
    if workers is None:
        if diagnostics is not None:
            diagnostics.update(reason='inventory_unavailable')
        return {}
    tabs = {tab['handle']: tab for tab in guard.terminal_frame['result']['terminals']}
    by_run, claims, seats, found = collections.defaultdict(list), collections.defaultdict(set), [], {}
    for row in rows:
        by_run[row.run or object()].append(row)
    worktrees = None
    if any(len(jobs) > 1 for jobs in by_run.values()):
        wts, wt_rt, _ = worktree_inventory_snapshot(guard)
        if wts is not None and wt_rt == runtime:
            worktrees = wts
    unproved = (RoleProblem, Refused, OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired)
    for run_id, jobs in by_run.items():
        for job in jobs:
            claims[os.path.normpath(job.worktree or '')].add(run_id)
        if not jobs[0].run:
            record_skip(jobs[0], 'worktree_or_run_invalid')
            continue
        try:
            run = sr._read_run(guard, run_id, runtime, {})
            row, home = _coordinator_home(jobs, run_id, run['coordinator_handle'], worktrees=worktrees)
        except unproved as error:
            record_skip(jobs[0], f'error:{type(error).__name__}')
            continue
        claims[os.path.normpath(home or '')].add(run_id)
        seats.append((row, home, run))
    for row, home, run in seats:
        try:
            worktree, project = _normalize_coordinator_worktree(home), row.repository.rpartition('/')[2]
            jobs = by_run[row.run]
            folders = {_normalize_coordinator_worktree(job.worktree) for job in jobs} - {None}
            if (worktree not in folders or len(claims[str(worktree)]) != 1
                    or reserved_role_worktree_reason(worktree, branch=row.branch)):
                record_skip(row, 'worktree_or_run_invalid')
                continue
            if run['state'] not in ('live', 'ended'):
                record_skip(row, 'run_unreadable')
                continue
            pane = tabs.get(run['coordinator_handle']) if run['state'] == 'live' else None
            if (pane is None or pane['handle'] in workers['by_handle'] or pane.get('connected') is not True
                    or pane.get('orphaned') is True or pane.get('executionHostId') != 'local'
                    or pane.get('worktreePath') != str(worktree)):
                # Without a live tab there is nothing to save. Any other mismatch may hide a coordinator that runs.
                beside = any(tab.get('connected') is not False and tab.get('worktreePath') == str(worktree)
                             and tab.get('agentIdentity') and handle not in workers['by_handle']
                             for handle, tab in tabs.items())
                absent = (pane is None or pane.get('connected') is False) and not beside
                record_skip(row, 'pane_unavailable' if absent or run['state'] == 'ended' else 'pane_unverified')
                continue
            receipt = _find_coordinator_receipt(worktree, objective_id=row.objective, run_id=row.run,
                                                run_holder=pane['handle'])
            # A tab counts as live unless Orca says that it is not. The records of tabs that are gone stay behind after
            # every return, so they decide nothing. A live one that names no Run may be this Run's, whatever job it was
            # started for. A single job's old record may name no job at all.
            if strict or len(jobs) > 1:
                names = {job.objective for job in jobs}
                others = {coordinator_status_path(folder, handle) for folder in folders for handle, tab in tabs.items()
                          if handle != pane['handle'] and tab.get('connected') is not False}
                if receipt.get('objective') not in (names if len(jobs) > 1 else names | {None}) or any(
                        path in others and (not _valid_coordinator_record(record) or record.get('run') in (None, row.run))
                        for folder in folders for path, record in _coordinator_receipts(folder, '.coordinator')):
                    record_skip(row, 'launch_record_unproved')
                    continue
            binding, route = coordinator_terminal_binding(pane), receipt['route']
            if (receipt['terminal'] != binding or pane.get('agentIdentity') != route['agent']
                    or route['agent'] not in ('claude', 'codex')):
                # Antigravity always returns in a new conversation, so its proved seat has none to save.
                fresh = (receipt['terminal'] == binding and route['agent'] == 'antigravity'
                         and pane.get('agentIdentity') in ('antigravity', 'agy'))
                record_skip(row, 'starts_fresh' if fresh else 'receipt_or_route_unverified')
                continue
            process, _ = _reopened_provider(dict(binding, agentIdentity=route['agent'], executionHostId='local'),
                                            role='coordinator', allow_unfenced=True, proc=proc)
            session = _live_coordinator_session(native, runtime, pane, route, proc=proc)
            entry = {
                'kind': 'coordinator', 'project': project, 'worktree': str(worktree),
                'incarnation': pane['incarnationId'], **route, 'session': session, 'process': process,
                'binding': {'runtime': {'orca_runtime': runtime}, 'run': row.run, 'objective': {
                    'repository': c.OWNER + '/' + project, 'objective': row.objective, 'worktree': str(worktree),
                    'branch': row.branch, 'run': row.run}},
            }
            if (row.repository == entry['binding']['objective']['repository'] and resume.coordinator_binding(entry)
                    and receipt.get('provider_session') in (None, session)):
                found[pane['handle']] = entry
            else:
                record_skip(row, 'binding_or_session_mismatch')
        except unproved as error:
            record_skip(row, f'error:{type(error).__name__}')
    if diagnostics is not None:
        diagnostics.clear()
        if found and not skipped:
            diagnostics.update(status='ok', open=len(all_rows), captured=len(found))
        elif found:
            diagnostics.update(status='partial', open=len(all_rows), captured=len(found), skipped=skipped)
        else:
            diagnostics.update(status='empty', reason='no_coordinators_verified', open=len(all_rows), captured=0,
                               skipped=skipped)
    return found


@dataclasses.dataclass(frozen=True)
class CoordinatorSeat:
    """One open objective whose coordinator is being brought back: what it ran and the panes that were its own."""
    worktree: pathlib.Path
    project: str
    objective: str
    run: str
    generation: int
    runtime: str
    receipt: dict
    session: str | None
    title: str
    former: tuple  # {'terminal': …, 'incarnation': …} of each pane that was this coordinator's

    @property
    def route(self):
        return self.receipt['route']

    def in_pane(self, pane):
        from om_roles_thin import RunSeat

        return RunSeat(pane['handle'], pane['incarnationId'], f"{pane['tabId']}:{pane['leafId']}", str(self.worktree),
                       self.runtime)


def _prove_agy_coordinator_process(adapter, seat, pane, *, proc):
    """Prove the live fresh launch from its bound receipt, native executable, and own settings folder."""
    import om_agents
    import om_core as c
    from om_roles_thin import live_terminal, read_status_file
    from om_toolchain import agy_version_path

    hold = 'The pane does not prove a guarded Antigravity launch for this objective and Run.'
    try:
        binding = coordinator_terminal_binding(pane)
        path = coordinator_status_path(seat.worktree, binding['handle'])
        shown = live_terminal(adapter, binding['handle'], seat.runtime)
        receipt = read_status_file(path)
        if (not shown or coordinator_terminal_binding(shown) != binding
                or om_agents.normalize(shown.get('agentIdentity')) != 'antigravity'
                or not _valid_coordinator_record(receipt) or receipt['terminal'] != binding
                or receipt['boot_id'] != boot_id() or receipt['route'] != seat.route
                or (receipt.get('objective'), receipt.get('run')) != (seat.objective, seat.run)
                or receipt.get('exception_card') != seat.receipt.get('exception_card')):
            raise ValueError(hold)
        process = receipt['process']
        pid = process['pid']
        pdir = pathlib.Path(proc) / str(pid)
        executable = pathlib.Path(receipt['executable'])
        snap, _, _ = _coordinator_kernel_state(pid, proc=proc, expected_parent=receipt['parent'],
                                               expected_pty=receipt['pty'], input_only=True)
        if (snap['process']['start_ticks'] != process['start_ticks'] or snap['cwd'] != str(seat.worktree)
                or not analyst_pane_matches(pdir, binding, unique=True)
                or not agy_version_path(executable) or not os.path.samefile(pdir / 'exe', executable.with_name('agy'))):
            raise ValueError(hold)
        argv = process_arguments(pdir)
        expected, _ = profile_launch_argv('antigravity', str(executable), seat.route['model'],
                                           seat.route['effort'], role='coordinator')
        if len(argv) not in (7, 9) or argv[1:3] != expected[1:] or argv[3] != '--agent' or argv[5] != '--settings':
            raise ValueError(hold)
        token = argv[4].removeprefix(COORDINATOR_AGY_AGENT_PREFIX)
        if argv[4] == token or not re.fullmatch(r'[0-9a-f]{16}', token):
            raise ValueError(hold)
        folder = _agy_seat_dir(seat.worktree, argv[4])
        settings = json.loads(argv[6])
        if len(argv) == 9:
            isolated = argv[7:] == ['--gemini_dir', str(folder)] and (folder / 'config').is_dir()
        else:   # started by a release that mounted the folder over ~/.gemini/config
            isolated = os.path.samefile(pdir / 'root' / c.HOME.relative_to('/') / '.gemini/config', folder)
        if (not isolated
                or settings.get('trustedWorkspaces') != [str(seat.worktree)]
                or not set(COORDINATOR_AGY_DENY_RULES) <= set(settings['permissions']['deny'])):
            raise ValueError(hold)
    except (Refused, OSError, ValueError, KeyError, TypeError, AttributeError):
        raise _hold_seat('rebind_launch_unverified', hold) from None
    return process


def _prove_coordinator_process(adapter, seat, pane, *, fenced, proc):
    """The provider running in this pane, proved to be the seat's route and conversation; `fenced` asks for its launch
    fence as well. A RoleProblem says what is missing."""
    from om_roles_thin import _rebind_provider_route, _reopened_provider

    if seat.route['agent'] == 'antigravity':
        return _prove_agy_coordinator_process(adapter, seat, pane, proc=proc)
    meta = dict(coordinator_terminal_binding(pane), agentIdentity=pane.get('agentIdentity'),
                executionHostId=pane.get('executionHostId'))
    if pane.get('agentIdentity') != seat.route['agent']:
        raise _hold_seat('route_mismatch', 'The pane runs another provider than the coordinator receipt names.')
    process, argv = _reopened_provider(meta, role='coordinator', allow_unfenced=not fenced, proc=proc)
    if fenced and seat.route['agent'] == 'codex' and argv[1:2] != ['resume']:
        # A first run has no session on its command line, so its screen must name it.
        if _live_coordinator_session(adapter, seat.runtime, pane, seat.route, proc=proc) != seat.session:
            raise _hold_seat('session_mismatch', 'The live Codex session differs from the retained one.')
        argv = [argv[0], 'resume', seat.session, *argv[1:]]
    project, projection = direct_claude_status(seat.worktree, seat.session)
    record = dict(projection, role='coordinator', project=project, provider_session=seat.session)
    _rebind_provider_route(adapter, seat.runtime, meta, argv, process, record, seat.route, allow_unfenced=not fenced)
    return process


def _prove_coordinator_session_absent(worktree, session, *, proc=pathlib.Path('/proc')) -> bool:
    """Whether no live owner provider names this session or holds its transcript. A process that cannot be read may."""
    import om_core as c
    from om_admin_fam_pod import LauncherScan
    from om_roles_thin import (
        RecordError, RoleProblem, _cmdline_holds_session, _known_session_identities, _rebind_live_process,
        _session_descriptor_claim, is_phone_container_process, process_stat, runs_provider,
    )

    scan, uid = LauncherScan(), c.uidgid()[0]
    identities = _known_session_identities({'provider_session': session, 'worktree': str(worktree)})
    try:
        for entry in pathlib.Path(proc).iterdir():
            scan.entry()
            if not entry.name.isdecimal() or int(entry.name) <= 1:
                continue
            try:
                row = scan.call(process_stat, int(entry.name), proc=pathlib.Path(proc))
                if row['uid'] != uid or is_phone_container_process(entry, row, budget=scan):
                    continue
                named = _cmdline_holds_session(entry / 'cmdline', session.lower().encode(), budget=scan)
                if ((named or any(_session_descriptor_claim(entry, session, identities, budget=scan, check_transcript=True)))
                        and scan.call(runs_provider, entry, in_argv=named)):
                    return False
            except (OSError, ValueError, Refused):
                if scan.call(_rebind_live_process, int(entry.name), proc=pathlib.Path(proc)) is not None:
                    return False
    except (OSError, ValueError, RecordError, RoleProblem):
        return False
    return True


def _require_resumable_objective(guard, row, project, cache, *, ran=False):
    """Hold a coordinator that was stopped on purpose: on hold, or closed while its job waits. Returns Pod's implement
    hold as text, or None: it keeps new work out, not a seat that ran before this Orca start.

    `ran`: its tab was still open when Orca stopped, so it comes back whatever its job waits for: nobody else would see
    that the wait ended.

    These are the checks of `coordinators resume-all`, on reads that go through the confined native adapter, because
    recovery runs as root. Evidence that cannot be read holds as well."""
    import om_core as c
    import om_pod_reads
    import om_resume_stopped as stopped
    import om_start_ready as ready
    from om_hermes_broker import pod_command

    def run_cmd(args, *, timeout):
        rc, out, err = guard.call(pod_command(*args[1:]) if args[0] == 'pod' else args, timeout=timeout)
        return 127 if rc is None else rc, *(raw.decode('utf-8', errors='replace') for raw in (out or b'', err or b''))

    issues, releases = cache.setdefault(row.repository, ({}, {}))
    try:
        env = stopped.ResumeStoppedEnv(
            project=project, repo_slug=row.repository, run_cmd=run_cmd, owner_uid=c.uidgid()[0],
            pod_objectives_dir=om_pod_reads.pod_objectives_home(home=c.HOME))
        if 'pod_hold' not in cache:
            cache['pod_hold'] = stopped._read_pod_role_hold(env)
        number = ready._objective_issue_number(row, row.repository, objectives_dir=env.resolved_pod_objectives_dir(),
                                               owner_uid=env.expected_owner_uid())
        if number is not None:
            issue = stopped._fetch_issue(number, env, issues)
            if issue is None or not isinstance(issue.get('labels'), list):
                raise _hold_seat('github_unavailable', f'The labels of issue #{number} could not be read.')
            if labels := ready.hold_or_wait_labels(issue['labels']):
                raise _hold_seat(ready.HOLD_LABEL if ready.HOLD_LABEL in labels else labels[0],
                                 f'Issue #{number} is on hold, so its coordinator is not resumed.')
        state, detail = ('ran', None) if ran else stopped._evaluate_waits(row, env, issues, releases)
    except ready.StartReadyRefused as held:
        raise _hold_seat(held.code, held.message) from None
    except om_pod_reads.Problem as held:
        raise _hold_seat(held.code, str(held)) from None
    if state not in ('ran', 'no_waits', 'all_met'):
        raise _hold_seat(detail or 'unknown_waits', (
            'This objective still waits and its coordinator has no tab any more, so it is not resumed.'))
    return cache['pod_hold']


def _seat_lead_run(seat, pane):
    """The lead on the seat's own receipt, or on the adoption marker of its pane."""
    return seat.receipt.get('lead_run') or recorded_lead_run(
        seat.worktree, (pane or {}).get('handle'), objective_id=seat.objective, run_id=seat.run)


def _exit_unfenced_coordinator(adapter, seat, pane, *, check_run, effect_check, proc):
    """Type one `/exit` into the seat's idle, proved, unfenced provider and wait until its process and session are gone.

    Returns the pane as it is then, or None when the tab went with it. The pane is recorded as the seat's own first,
    with its Run and proved conversation, so a later pass can finish a slow exit from the bare shell."""
    from om_roles_thin import (
        _local_role_call, _pane_turn_idle, _rebind_live_process, live_terminal, require_empty_composer,
    )

    handle = pane['handle']
    if os.environ.get('ORCA_TERMINAL_HANDLE') == handle:
        raise _hold_seat('self_fence_forbidden', 'A coordinator cannot fence its own tab.')
    process = _prove_coordinator_process(adapter, seat, pane, fenced=False, proc=proc)
    if not _pane_turn_idle(adapter, pane):
        raise _hold_seat('seat_mid_turn', 'The coordinator is working; it is fenced once it is idle.')
    require_empty_composer(adapter, pane, seat.runtime)
    check_run(pane)
    if not _record_coordinator_adoption(seat.worktree, pane, seat.objective, seat.route, run=seat.run,
                                        session=seat.session, lead_run=_seat_lead_run(seat, pane),
                                        effect_check=effect_check):
        raise _hold_seat('coordinator_pane_unrecorded', 'The pane could not be recorded before its exit.')
    reply = _local_role_call(adapter, 'terminal', 'send', '--terminal', handle, '--text', '/exit', '--enter', write=True)
    if reply.get('ok') is not True and reply.get('outage') is False:
        raise _hold_seat('coordinator_exit_refused', f"Orca did not take /exit ({reply.get('code')}).")
    deadline = time.monotonic() + COORDINATOR_EXIT_TIMEOUT
    while True:
        running = _rebind_live_process(process['pid'], proc=proc)
        now = live_terminal(adapter, handle, seat.runtime)
        if ((running is None or running['start_ticks'] != process['start_ticks'])
                and not (now or {}).get('agentIdentity')
                and _prove_coordinator_session_absent(seat.worktree, seat.session, proc=proc)):
            return now
        if time.monotonic() >= deadline:
            raise _hold_seat('coordinator_exit_pending', 'The coordinator has not finished /exit; run the recovery again.')
        time.sleep(0.25)


def _close_rekeyed_agy_tab(adapter, seat, *, before_close, effect_check, proc):
    """Close only a processless successor of this receipt's exact pane, with no Run but the seat's own.

    Orca answers for the renamed tab with the Run of its pane, which still names the old handle."""
    import om_agents
    from om_admin_fam_pod import is_processless_disconnected_terminal
    from om_roles_thin import _rebind_read, close_dead_tab, recovery_inventory

    old = seat.receipt['terminal']
    rows, _ = recovery_inventory(adapter, seat.runtime)
    keys = ('worktreeId', 'worktreePath', 'tabId', 'leafId')
    candidates = [row for row in rows if all(row.get(key) == old[key] for key in keys)]
    if len(candidates) != 1:
        return None
    tab = candidates[0]
    handle = tab['handle']
    if (handle == old['handle'] or tab.get('executionHostId') != 'local'
            or om_agents.normalize(tab.get('agentIdentity')) != 'antigravity'
            or not is_processless_disconnected_terminal(tab)):
        return None
    before_close()
    current, _ = _rebind_read(adapter, 'orchestration', 'run-current', '--from', handle, runtime=seat.runtime)
    held = current.get('run', '')
    if held is not None and (not isinstance(held, dict) or (held.get('id'), held.get('coordinator_handle')) != (
            seat.run, old['handle'])):
        raise _hold_seat('rebind_run_conflict', 'The restored Antigravity tab was not proved free of a Run.')
    if close_dead_tab(adapter, tab, seat.runtime, session=None, proc=proc,
                      effect_check=effect_check or (lambda: None)) == 'closed':
        return handle
    return None


def _owner_pod_config(adapter):
    """j3w1's own Pod settings. Recovery runs as root, and Pod asked by root names root's settings file."""
    from om_hermes_broker import pod_command

    rc, out, _ = adapter.call(pod_command('config', '--json'), timeout=15)
    try:
        return _parse_pod_json_object(out) if rc == 0 else None
    except (ValueError, RecursionError):
        return None


def fence_in_place_coordinator(adapter, seat, pane, *, agent_tabs, check_run, record_close,
                               effect_check=None, proc, deadline=None):
    """Start the seat behind its fence, using a fresh conversation for Antigravity.

    `pane` is its live unfenced tab, its own bare shell, or None when it has no tab. It restarts in that tab, or in a
    new one when the tab ended. `agent_tabs` reads the worktree's provider tabs again. `check_run` proves again that
    the seat may take its Run, with that pane or with None for a new one: it is the last read before each exit, tab
    and start. `effect_check` is asked before each file this writes. The caller holds the worktree lock."""
    from om_orca_resume import check_no_restored_role_session
    from om_roles_thin import _rebind_live_process, agent_executable, live_terminal, require_idle_shell

    had_tab = pane is not None
    fresh_agy = seat.route['agent'] == 'antigravity'
    if fresh_agy:
        if had_tab and pane.get('agentIdentity'):
            raise _hold_seat('rebind_launch_unverified', 'A live Antigravity pane is held for inspection.')
        try:
            eligible, _ = _assess_kept_coordinator_route(seat.route, reserved_tier=seat.receipt.get('reserved_tier'),
                                                         pod_config_reader=lambda: _owner_pod_config(adapter),
                                                         coming_back=True)
        except Refused as unread:
            if unread.code != 'coordinator_quota_unreadable':
                raise
            eligible = True     # A failed usage read stops no comeback: the seat ran on this route.
        if not eligible:
            raise _hold_seat('coordinator_no_eligible_route', 'The retained Antigravity route is not currently eligible.')

        def check_agy_absent():
            prior = seat.receipt['process']
            process = (_rebind_live_process(prior['pid'], proc=proc)
                       if seat.receipt['boot_id'] == boot_id() else None)
            if process and process['start_ticks'] == prior['start_ticks']:
                raise _hold_seat('coordinator_session_live_elsewhere', 'The earlier Antigravity process still exists.')
            if agent_tabs():
                raise _hold_seat('pane_changed', 'An agent tab opened in this worktree during the recovery.')

        def check_fresh_start(tab):
            check_agy_absent()
            check_no_restored_role_session(adapter, str(seat.worktree))
            check_run(tab)
    else:
        check_fresh_start = check_run
    lead_run = _seat_lead_run(seat, pane)  # read before the exit, which may take the pane away
    call = _orca_caller(adapter, seat.runtime)
    if had_tab:     # Asked before the exit: a tab that cannot be closed leaves the running coordinator alone.
        _close_old_coordinator_tabs(seat.worktree, seat.project, call, adapter=adapter, record_close=record_close,
                                    effect_check=effect_check, proc=proc,
                                    **({'beside': pane} if pane.get('agentIdentity') else {'keep': {pane['handle']}}))
    if had_tab and pane.get('agentIdentity'):
        pane = _exit_unfenced_coordinator(adapter, seat, pane, check_run=check_run, effect_check=effect_check, proc=proc)
        if pane is not None and pane.get('connected') is not True:
            _close_own_old_tabs(adapter, seat, [pane], effect_check=effect_check, record_close=record_close, proc=proc)
    if not fresh_agy and not _prove_coordinator_session_absent(seat.worktree, seat.session, proc=proc):
        raise _hold_seat('coordinator_session_live_elsewhere', 'Another process still runs this conversation.')
    for _, handoff in _coordinator_receipts(seat.worktree, '.coordinator-launch'):
        if not _valid_coordinator_handoff(handoff) or (
                handoff['boot_id'] == boot_id() and boottime() <= handoff['expires_at']):
            raise _hold_seat('coordinator_launch_pending', 'A start of this coordinator is still open; it expires by itself.')
    if fresh_agy and not had_tab:
        def before_close():
            check_agy_absent()
            check_run(None)

        closed = _close_rekeyed_agy_tab(adapter, seat, before_close=before_close, effect_check=effect_check, proc=proc)
        if closed:
            record_close(closed)
    from om_roles_thin import coordinator_route_tier

    card, switch, tier = (seat.receipt.get(key) for key in ('exception_card', 'route_switch', 'reserved_tier'))
    step_tier = seat.receipt.get('tier')
    if (step_tier is None and tier is None and switch is None
            and coordinator_route_tier(seat.route, recorded=True) == 'complex'
            and seat.route.get('effort') != 'high'):
        step_tier = 'complex'
    bound = dict(exception_card=card, route_switch=switch, reserved_tier=tier, step_tier=step_tier,
                 resume_session=seat.session,
                 objective=seat.objective, run=seat.run, lead_run=lead_run,
                 before_effect=check_fresh_start, effect_check=effect_check)
    executable = agent_executable(seat.route['agent'])
    if pane is not None and pane.get('connected') is True:
        require_idle_shell(adapter, pane, seat.runtime, proc=proc)
        import om_core as c
        resolved = _resolve_coordinator_executable(seat.route['agent'], executable, owner_uid=c.uidgid()[0])
        binding, code = coordinator_terminal_binding(pane), 'fenced_in_place'
        _start_coordinator_in_pane(seat.worktree, binding, seat.route, resolved, seat.title, call=call, adapter=adapter,
                                   proc=proc, fail_code='coordinator_launch_unproved', **bound)
    else:
        if not had_tab and not fresh_agy:
            check_no_restored_role_session(adapter, str(seat.worktree))
        if agent_tabs():
            raise _hold_seat('pane_changed', 'An agent tab opened in this worktree during the recovery.')
        # In root recovery only the owner pane should stage the Antigravity configuration and prove isolation.
        binding = _launch_coordinator_pane(seat.worktree, seat.route, executable=executable, native=call,
                                           preflight_agy=not fresh_agy or os.geteuid() != 0, adapter=adapter,
                                           record_close=record_close, proc=proc, **bound)['terminal']
        code = 'fenced_session_resumed'

    wait_ms = COORDINATOR_FENCE_WAIT_MS
    if deadline is not None:
        wait_ms = min(wait_ms, max(0, int((deadline - time.monotonic()) * 1000)))
    if wait_ms > 0:
        with contextlib.suppress(OSError, ValueError):
            call('terminal', 'wait', '--terminal', binding['handle'], '--for', 'tui-idle', '--timeout-ms',
                 str(wait_ms), timeout=wait_ms / 1000 + 5)
    receipt_deadline = time.monotonic() + COORDINATOR_RECEIPT_TIMEOUT
    if deadline is not None:
        receipt_deadline = min(receipt_deadline, deadline)
    receipt, gap = _verify_coordinator_replacement(
        seat.worktree, binding, seat.route, native=call, deadline=receipt_deadline,
        exception_card=card, expected_route_switch=switch)
    if receipt is None:
        raise _hold_seat('coordinator_relaunch_unverified', f'The fenced start has no verified receipt yet ({gap}).')
    pane = live_terminal(adapter, binding['handle'], seat.runtime) or {}
    _prove_coordinator_process(adapter, seat, pane, fenced=True, proc=proc)
    return pane, 'fenced_fresh_session' if fresh_agy else code


def _own_live_tabs(live, receipt, *, proc):
    """The one live tab whose provider names the coordinator's own conversation, beside tabs that name another one."""
    from om_roles_thin import RoleProblem, _reopened_provider

    session, named = receipt.get('provider_session'), {}
    for tab in live:
        with contextlib.suppress(RoleProblem, Refused):
            argv = _reopened_provider(dict(coordinator_terminal_binding(tab), agentIdentity=tab['agentIdentity'],
                                           executionHostId=tab.get('executionHostId')),
                                      role='coordinator', allow_unfenced=True, proc=proc)[1]
            named[tab['handle']] = {word for word in argv if UUID.fullmatch(word)}
    own = [tab for tab in live if session and session in named.get(tab['handle'], ())]
    if len(own) != 1 or any(not named.get(tab['handle']) for tab in live):
        raise _hold_seat('duplicate_tabs', 'Several tabs are live and not exactly one is proved to be this coordinator: '
                         + ', '.join(tab['handle'] for tab in live))
    return own


def _coordinator_tabs(seat):
    """Which tabs of the seat's worktree are its own: by its receipts, or the conversation Orca saved for the pane."""
    from om_roles_thin import _RoleTabs

    return _RoleTabs({'role': 'coordinator', 'project': seat.project, 'worktree': str(seat.worktree),
                      'provider_session': seat.session}, own=seat.former)


def _close_own_old_tabs(adapter, seat, rows, *, live_seat=None, effect_check=None, record_close=None, proc):
    """Close every tab in `rows` that was the seat's own and has ended, or hold: no close, no start.

    A sleeping tab needs the whole proof of `close_dead_tab`. One that ended in this Orca start still names the exact
    pane of a receipt, so it needs only a fresh read of that pane and the process proof."""
    from om_admin_fam_pod import is_processless_disconnected_terminal
    from om_roles_thin import (
        RoleProblem, _local_role_call, close_dead_tab, live_terminal, operator_closed_reason, prove_tab_unused,
    )

    ended = [row for row in rows if row.get('connected') is False and row.get('worktreePath') == str(seat.worktree)]
    if not ended:
        return
    tabs, effect_check = _coordinator_tabs(seat), effect_check or (lambda: None)
    incarnations = {(row['terminal'], row['incarnation']) for row in seat.former if row['incarnation']}

    def exact(tab):
        return (tab.get('connected') is False and tab.get('executionHostId') == 'local'
                and (tab.get('handle'), tab.get('incarnationId')) in incarnations)

    tabs.require_known(ended)
    for row in ended:
        if not tabs.own(row):
            continue
        handle = row['handle']
        try:
            if is_processless_disconnected_terminal(row):
                close_dead_tab(adapter, row, seat.runtime, session=seat.session, effect_check=effect_check, proc=proc,
                               live_seat=live_seat)
            else:
                prove_tab_unused(row, seat.session, worktree=str(seat.worktree),
                                 holder=live_seat[1]() if live_seat else None, proc=proc)
                now = live_terminal(adapter, handle, seat.runtime)
                if now is not None and not exact(now):
                    raise _hold_seat('pane_changed', 'it is no longer the ended pane of its receipt.')
                if now is not None:
                    effect_check()
                    _local_role_call(adapter, 'terminal', 'close', '--terminal', handle, write=True)
                    left = live_terminal(adapter, handle, seat.runtime)
                    if left is not None:
                        closed_reason = operator_closed_reason(
                            left, handle, session=seat.session, worktree=str(seat.worktree),
                            holder=live_seat[1]() if live_seat else None, proc=proc, **_closed_tab_facts(row),
                        )
                        if closed_reason is not None:
                            raise _hold_seat('old_tab_open', closed_reason)
        except RoleProblem as problem:
            raise RoleProblem(problem.outcome, problem.code.removeprefix('rebind_'),
                              f'Its old tab {handle} is still open, so nothing was started: {problem}') from problem
        if record_close:
            record_close(handle)


def _require_plain_shell(adapter, row, *, proc):
    """Hold while a coordinator's own pane runs again without a named agent: Orca shows a waking tab like that first.

    Only the shell that its ended provider left there, now idle at an empty prompt, is no coordinator."""
    from om_roles_thin import RoleProblem, _recovery_listing, require_idle_shell

    try:
        require_idle_shell(adapter, row, _recovery_listing(adapter, only=row['handle'])[1], proc=proc)
    except RoleProblem as problem:
        raise RoleProblem('waiting', 'coordinator_tab_waking', f"{row['handle']} is a coordinator tab that may be waking "
                          f'({problem.code}).') from None


def _old_coordinator_tabs(worktree, call, *, keep=(), adapter=None, proc=None):
    """Every other tab in this worktree that was a coordinator's own, as (its row, its conversation), live ones too.

    A sleeping tab that may be one, without proof, stops the start: nothing is ever opened beside it. Worker tabs, plain
    shells and tabs with another saved conversation are proved not to be one."""
    from om_orca_names import _rows
    from om_roles_thin import _RoleTabs

    try:
        rows = _rows(call('terminal', 'list', '--worktree', 'path:' + str(worktree)), 'terminals')
    except (Refused, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        raise _hold_seat('terminal_inventory_unavailable',
                         f'The tabs of {worktree} could not be read ({type(error).__name__}).') from None
    here = [row for row in rows
            if isinstance(row, dict) and row.get('worktreePath') == str(worktree) and row.get('handle') not in keep]
    if not here:
        return []
    own = [(record['terminal'], record.get('provider_session'))
           for _, record in _coordinator_receipts(worktree, '.coordinator')
           if _valid_coordinator_record(record) and record['terminal']['worktreePath'] == str(worktree)]
    panes = [{'terminal': pane['handle'], 'pane_key': f"{pane['tabId']}:{pane['leafId']}"} for pane, _ in own]
    tabs = _RoleTabs({'role': 'coordinator', 'worktree': str(worktree)}, own=panes)
    sessions = {session for _, session in own if session}
    found, unproved = [], []
    for row in here:
        ended = row.get('connected') is False
        if ended and not tabs.own(row) and tabs.saved(row) not in sessions:
            unproved.append(row)
            continue
        if not ended and not tabs.own(row):
            continue
        if not ended and row.get('agentIdentity') in (None, '', 'shell'):
            if (row['handle'], row.get('incarnationId')) not in {(pane['handle'], pane['incarnationId']) for pane, _ in own}:
                _require_plain_shell(adapter or _LocalOrcaAdapter(), row, proc=PROC if proc is None else proc)
            continue
        named = {session for pane, session in own if session and (
            pane['handle'] == row['handle'] or f"{pane['tabId']}:{pane['leafId']}" == tabs.key(row))}
        found.append((row, tabs.saved(row) if tabs.saved(row) in sessions else named.pop() if len(named) == 1 else None))
    tabs.require_known(unproved)    # Asked once: its first answer names every tab that is proved not the coordinator's.
    return found


def _require_seen_tabs(worktree, call, seen):
    """Refuse while this worktree has a tab that Watch itself has not looked at (#1304 R1.10): nothing opens beside it."""
    from om_orca_names import _rows

    try:
        rows = _rows(call('terminal', 'list', '--worktree', 'path:' + str(worktree)), 'terminals')
        unseen = [row['handle'] for row in rows if row.get('worktreePath') == str(worktree) and row['handle'] not in seen]
    except (Refused, OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as error:
        unseen = [f'unread ({type(error).__name__})']
    if unseen:
        refused = Refused('coordinator_tabs_unseen', detail=f"No coordinator was started in {worktree}. Tabs: {', '.join(unseen)}")
        refused.nothing_started = True
        raise refused


def _start_refused(problem):
    """A hold that a later try can clear keeps its own code, so the recovery asks again. Any other names the open tab."""
    own = problem.outcome == 'waiting' or problem.code == 'coordinator_active' or problem.code in _COORDINATOR_WAITS
    refused = Refused(problem.code if own else 'coordinator_old_tab_open',
                      detail=f'No coordinator was started: {problem.message}')
    refused.nothing_started = True
    return refused


def _close_old_coordinator_tabs(worktree, project, call, *, adapter=None, keep=(), beside=None, effect_check=None,
                                record_close=None, proc=None):
    """Before a coordinator starts here, each old tab of a coordinator is closed with the proof of `close_dead_tab`.

    One that cannot be closed is named and nothing starts (#1304 R1.10). `beside` is the live tab this start replaces: a
    caller asks before it closes that one, so a refusal leaves the running coordinator alone."""
    from om_roles_thin import RoleProblem, _recovery_listing, _reopened_provider

    proc, live_seat = PROC if proc is None else proc, None
    if beside:
        def provider():
            with contextlib.suppress(RoleProblem, Refused):
                return _reopened_provider(dict(coordinator_terminal_binding(beside), agentIdentity=beside.get('agentIdentity'),
                                               executionHostId=beside.get('executionHostId')),
                                          role='coordinator', allow_unfenced=True, proc=proc)[0]
            return None         # Nobody else may hold the conversation then.

        keep, live_seat = {*keep, beside['handle']}, (beside['handle'], provider)
    try:
        for row, session in _old_coordinator_tabs(worktree, call, keep=keep, adapter=adapter, proc=proc):
            handle = row['handle']
            if row.get('connected') is not False:
                raise _hold_seat('coordinator_active', f'{handle} is still a live coordinator tab here.')
            adapter = adapter or _LocalOrcaAdapter()
            _, runtime = _recovery_listing(adapter, only=handle)
            pane = {'terminal': handle, 'incarnation': row.get('incarnationId'), 'pane_key': f"{row['tabId']}:{row['leafId']}"}
            _close_own_old_tabs(adapter, types.SimpleNamespace(
                worktree=worktree, project=project, session=session, runtime=runtime, former=(pane,)), [row],
                live_seat=live_seat, effect_check=effect_check, record_close=record_close, proc=proc)
    except RoleProblem as problem:
        raise _start_refused(problem) from problem


def _recover_coordinator(adapter, guard, row, view, item, *, placed, effect_check=None, proc):
    """Bring one coordinator back and fill in `item`. False means its Run ended, so nothing is owed.

    Everything that could make a later step unsafe is read first: while any of it is unproved, nothing is typed, opened
    or closed and the Run stays where it is."""
    import om_seat_report as sr
    from om_admin_fam_pod import clean, terminal_inventory_snapshot
    from om_admin_store import StoreError
    from om_orca_resume import check_no_restored_role_session
    from om_roles_thin import RoleProblem, reassociate_run, run_seat_state, run_source_state, wake_waiting_mail

    run, begun = placed.run, view['begun']
    if row.problem is not None:
        raise _hold_seat('pod_objective_unreadable', f'Pod cannot read this objective: {row.problem}')
    if placed.problem is not None:
        raise placed.problem
    worktree = _normalize_coordinator_worktree(placed.home)
    if worktree is None or not row.run:
        raise _hold_seat('coordinator_run_missing' if worktree else 'coordinator_worktree_missing',
                         'The open objective does not name its worktree and Run.')
    if reserved := reserved_role_worktree_reason(worktree, branch=row.branch):
        raise _hold_seat('reserved_role_worktree', reserved)
    if run['state'] == 'ended' and run['code'] != 'run_not_found':
        return False
    if view['homes'][str(worktree)] > 1:
        raise _hold_seat('duplicate_worktree_objectives',
                         f"{view['homes'][str(worktree)]} coordinators with Runs of their own claim this worktree.")
    if run['state'] != 'live':
        raise _hold_seat(run['code'] or 'run_unreadable', 'Orca does not prove a live Run for this open objective.')
    exact_path = [space for space in view['worktrees'] if space['path'] == str(worktree)]
    spaces = [space for space in exact_path if space['host_id'] == 'local' and not space['is_archived']]
    if len(spaces) != 1:
        # Capture the relevant rows from the same complete snapshot that triggered the hold.
        branch = (row.branch or '').removeprefix('refs/heads/')
        branch_elsewhere = [
            space for space in view['worktrees']
            if branch and space['path'] != str(worktree) and isinstance(space['branch'], str)
            and space['branch'].removeprefix('refs/heads/') == branch
        ]

        def sample(rows):
            return [
                {**{key: clean(space[key], 200) for key in ('id', 'instance_id', 'path', 'host_id', 'branch')},
                 'is_archived': space['is_archived']}
                for space in rows[:8]
            ]

        item['workspace_inventory'] = {
            'runtime': clean(view['runtime'], 200), 'total': len(view['worktrees']),
            'exact_path_count': len(exact_path), 'eligible_count': len(spaces),
            'exact_path_rows': sample(exact_path),
            'branch_elsewhere_count': len(branch_elsewhere), 'branch_elsewhere_rows': sample(branch_elsewhere),
        }
        raise _hold_seat('coordinator_workspace_unproved',
                         f'Orca lists {len(spaces)} eligible local workspaces among {len(exact_path)} exact-path '
                         f'matches, with {len(branch_elsewhere)} same-branch matches at other paths.')
    space, workers = spaces[0], view['workers']
    if space['id'] in workers['unverified_worktrees']:
        raise _hold_seat('worker_scope_unverified', 'The active workers of this worktree could not be told apart.')

    def note_begun(run_id, *, back=False):
        if view['note_begun'] is None:
            return
        if effect_check:
            effect_check()
        try:
            view['note_begun'](run_id, back=back)
        except (StoreError, OSError, ValueError) as error:
            if not back:
                raise RoleProblem('waiting', 'coordinator_note_unsaved', f'Nothing was closed: {error}'[:200]) from None

    def tabs():
        rows, runtime, problem = terminal_inventory_snapshot(guard)
        if rows is None or runtime != view['runtime']:
            raise _hold_seat('terminal_inventory_unavailable', problem or 'The Orca runtime changed.')
        raw = {tab['handle']: tab for tab in guard.terminal_frame['result']['terminals']}
        return raw, [raw[tab['handle']] for tab in rows if tab['connected'] and tab['handle'] not in workers['by_handle']
                     and (tab['worktree_id'] == space['id'] or tab['worktree'] == str(worktree))]

    beside = set()      # Live tabs proved to run another conversation than this coordinator's.
    providers = lambda: [tab for tab in tabs()[1] if tab.get('agentIdentity') and tab['handle'] not in beside]
    with _coordinator_worktree_lock(worktree):
        every, here = tabs()
        live = [tab for tab in here if tab.get('agentIdentity')]
        # A worker of an earlier Orca start may be back here in a tab that no worker row names any more.
        if len(live) > 1 and not any(old['worktree_id'] == space['id'] for old in workers['old']):
            raise _hold_seat('duplicate_tabs', 'Several coordinator tabs are live: ' + ', '.join(t['handle'] for t in live))
        holder, owned = run['coordinator_handle'], []
        live_single = live[0]['handle'] if len(live) == 1 else None
        receipt = _find_coordinator_receipt(worktree, objective_id=row.objective, run_id=row.run, run_holder=holder,
                                            live_handle=live_single, former=owned,
                                            sealed_source=(row.repository, row.branch))
        route, own = receipt['route'], receipt['terminal']
        item['old_handle'] = own['handle']
        if len(live) > 1:
            named, live = live, _own_live_tabs(live, receipt, proc=proc)
            beside.update(tab['handle'] for tab in named if tab not in live)
        # A bare shell is the seat's own when it is the receipt's pane, or the one an earlier pass typed /exit into.
        shells = [] if live else [tab for tab in here if not tab.get('agentIdentity') and (
            (tab['handle'], tab['incarnationId']) == (own['handle'], own['incarnationId'])
            or _is_coordinator_adopted(worktree, tab, row.objective))]
        if len(shells) > 1:
            raise _hold_seat('multiple_connected_shells', 'Several shells in this worktree were this coordinator.')
        pane = next(iter(live or shells), None)
        if pane is None and (every.get(holder) or {}).get('connected') is True:
            raise _hold_seat('run_holder_elsewhere', f'The live pane {holder} holds this Run.')

        fresh_agy = route['agent'] == 'antigravity'
        session = None if fresh_agy else receipt.get('provider_session')
        if not fresh_agy and session is None:
            proved = _sealed_coordinator_sessions(worktree, objective_id=row.objective, run_id=row.run, handle=own['handle'])
            for tab in filter(None, (own, pane)):
                proved.add(_recorded_coordinator_session(worktree, tab, row.objective, row.run))
            decided = own['handle'] in (holder, live_single)
            saved_tabs = [own] if decided else list(owned)
            if pane is not None and (not live or pane['handle'] == own['handle']):
                saved_tabs.append(pane)
            proved.update(_saved_codex_coordinator_sessions(worktree, route, saved_tabs, worktree_id=space['id']))
            proved.discard(None)
            if len(proved) == 1:
                session = proved.pop()
            elif not proved and live and own['handle'] == pane['handle']:
                session = _live_coordinator_session(adapter, view['runtime'], pane, route, proc=proc)
            else:
                raise _hold_seat('coordinator_session_unproved', (
                    'Multiple conversations found for this coordinator.' if len(proved) > 1
                    else 'Neither the receipt, its live pane, one sealed capture nor an earlier recovery names the conversation.'))
        panes = {tab['handle']: tab for tab in (*owned, own, *filter(None, (pane,)))}
        former = [{'terminal': handle, 'incarnation': tab['incarnationId'], 'pane_key': f"{tab['tabId']}:{tab['leafId']}"}
                  for handle, tab in panes.items()]
        seat = CoordinatorSeat(
            worktree, view['project'](row), row.objective, row.run, run['generation'], view['runtime'], receipt, session,
            _coordinator_tab_title(view['project'](row), route, space['raw'].get('displayName'),
                                   receipt.get('exception_card')),
            tuple(former))

        def check_run(tab):
            if tab:
                run_seat_state(adapter, seat.in_pane(tab), seat.run, former=former, generation=seat.generation)
            else:
                run_source_state(adapter, seat.run, runtime=seat.runtime, worktree=str(worktree), former=former,
                                 generation=seat.generation)

        rest = [tab for tab in every.values() if tab['handle'] != (pane or {}).get('handle')]
        closed = lambda handle: item.setdefault('closed_restored_tabs', []).append(handle)
        # Orca keeps a sleeping tab's handle but not its incarnation, so the Run may still name one that goes first.
        if holder not in {tab['handle'] for tab in rest if tab.get('connected') is False and _coordinator_tabs(seat).own(tab)}:
            check_run(pane)
        code, implement_hold, goes_on, noted = 'already_live', None, row, seat.run in begun
        live_proc = None
        try:
            if not live:
                raise _hold_seat('rebind_launch_unverified', 'No live coordinator.')
            live_proc = _prove_coordinator_process(adapter, seat, pane, fenced=True, proc=proc)
        except RoleProblem as gap:
            if gap.code not in ('rebind_launch_unverified', 'rebind_session_unavailable'):
                raise
            own_tabs = _coordinator_tabs(seat)
            goes_on, implement_hold = _require_resumable_seat(
                guard, sorted(placed.jobs, key=lambda job: job is not row), seat.project, view['eligibility'],
                ran=pane is not None or noted or any(own_tabs.here(tab) and own_tabs.own(tab) for tab in rest))
            check_no_restored_role_session(adapter, str(worktree), readable=True)       # Before any close, /exit or start.

            orca, adapter = adapter.orca, copy.copy(adapter)

            def noting(*words, write=False, **options):
                """Once its own tab may be gone, a waiting coordinator would stay away: note it right before that.

                Beside one that still runs, the close of a leftover tab changes nothing: only its /exit counts."""
                nonlocal noted
                if (write and goes_on.waits != () and not noted and words[:2] != ('worktree', 'set')
                        and not (live and words[:2] == ('terminal', 'close'))):
                    note_begun(seat.run)
                    noted = True
                return orca(*words, write=write, **options)

            adapter.orca = noting
            if not fresh_agy:
                _close_own_old_tabs(adapter, seat, rest, effect_check=effect_check, record_close=closed, proc=proc,
                                    live_seat=(pane['handle'], lambda: _prove_coordinator_process(
                                        adapter, seat, pane, fenced=False, proc=proc)) if live else None)
            check_run(pane)
            pane, code = fence_in_place_coordinator(adapter, seat, pane, agent_tabs=providers, check_run=check_run,
                                                    record_close=closed, effect_check=effect_check, proc=proc,
                                                    deadline=view.get('deadline'))
        item.update(handle=pane['handle'], fenced=True)

        @contextlib.contextmanager
        def still_fenced():
            _prove_coordinator_process(adapter, seat, pane, fenced=True, proc=proc)
            yield

        reassociate_run(adapter, seat.in_pane(pane), seat.run, former=former, generation=seat.generation,
                        guard=still_fenced)
        item.update(associated=True)
        update_coordinator_launch_metadata(worktree, coordinator_terminal_binding(pane), provider_session=session,
                                           objective=row.objective, run=row.run, effect_check=effect_check)
        item.update(status='fresh' if code == 'fenced_fresh_session' else 'back', code=code)
        notes = [f'It starts no new work: {implement_hold}'] if implement_hold else []
        if code == 'already_live' and not fresh_agy:
            try:
                if any(tab.get('connected') is False and tab.get('worktreePath') == str(worktree) for tab in rest):
                    check_no_restored_role_session(adapter, str(worktree), readable=True)
                _close_own_old_tabs(adapter, seat, rest, effect_check=effect_check, record_close=closed, proc=proc,
                                    live_seat=(pane['handle'], lambda: _prove_coordinator_process(
                                        adapter, seat, pane, fenced=True, proc=proc)))
            except RoleProblem as left:
                notes.append(str(left).replace(', so nothing was started', ''))
        if code != 'already_live':
            cards = _owner_wait_ids(vars(w) for job in placed.jobs if job.run == seat.run for w in job.waits or ())
            prompt = f'pod resume --objective {goes_on.objective}' + _owner_wait_note(cards)
            prompted, gap = _send_coordinator_prompt(pane['handle'], prompt,
                                                     agent=route['agent'], native=_orca_caller(adapter, seat.runtime))
            if not prompted:
                notes.append(f'It was not told to run pod resume ({gap}).')
        if left := wake_waiting_mail(adapter, seat.run, pane['handle'], seat.runtime,
                                     always=code != 'already_live',
                                     process=live_proc if code == 'already_live' else None,
                                     proc=proc):
            notes.append(left)
        if notes:
            item['message'] = ' '.join(notes)
        if noted:
            note_begun(seat.run, back=True)
    return True


COORDINATORS_AT_ONCE = 4
# A hold that can pass by itself. The service's sweep tries such a seat again; any other hold needs a person.
_COORDINATOR_WAITS = frozenset((
    'seat_mid_turn', 'unsent_composer_text', 'composer_state_unverified', 'shell_not_idle', 'pane_changed',
    'coordinator_exit_pending', 'coordinator_launch_pending', 'coordinator_relaunch_unverified', 'coordinator_lock_busy',
    'coordinator_session_live_elsewhere', 'terminal_inventory_unavailable', 'terminal_list_incomplete',
    'github_unavailable', 'pod_objective_unreadable', 'pod_config_unreadable', 'run_use_unverified'))


def _require_resumable_seat(guard, jobs, project, cache, *, ran=False):
    """(the first job that may go on, what holds new work there). The coordinator stays away only when every job does.

    Then a hold that can pass by itself is the one named, so that the sweep asks again; otherwise the first job's. One
    that `ran` until Orca stopped prefers a job that does not wait, and comes back for a waiting one as well."""
    from om_roles_thin import RoleProblem

    for options in ({}, {'ran': True}) if ran else ({},):
        first = None
        for row in jobs:
            try:
                return row, _require_resumable_objective(guard, row, project, cache, **options)
            except RoleProblem as held:
                if first is None or (held.code in _COORDINATOR_WAITS and first.code not in _COORDINATOR_WAITS):
                    first = held
    raise first


def recorded_coordinator_homes(project, run_id, holder) -> dict:
    """{folder: the job it was started for} from the launch record of the exact tab that a Run names; {} without one."""
    from om_roles_thin import read_status_file, status_path

    found = {}
    if holder:
        name = hashlib.sha256(holder.encode()).hexdigest()[:32]
        for path in status_path(project, name).parent.parent.glob(f'*/{name}.coordinator'):
            with contextlib.suppress(OSError, ValueError, RecursionError, Refused):
                record = read_status_file(path)
                if (_valid_coordinator_record(record) and record['terminal']['handle'] == holder
                        and record.get('run') in (None, run_id)
                        and coordinator_status_path(pathlib.Path(record['terminal']['worktreePath']), holder) == path):
                    found[record['terminal']['worktreePath']] = record.get('objective')
    return found


def _norm_branch(branch):
    return branch.removeprefix('refs/heads/') if isinstance(branch, str) and branch else None


def _worktree_live_branch(worktrees, home):
    if not worktrees or not home:
        return None
    home_norm = os.path.normpath(home)
    matched = [w for w in worktrees if w.get('host_id') == 'local' and not w.get('is_archived')
               and os.path.normpath(w.get('path') or '') == home_norm]
    return matched[0].get('branch') if len(matched) == 1 else None


def _coordinator_home(jobs, run_id, holder, *, worktrees=None):
    """(the job this coordinator is brought back for, its folder). One Run is one coordinator, however many jobs it holds.

    The launch record of the exact tab that the Run names says where the coordinator lives: a job may name another folder.
    Without that record it is the one folder of its jobs with a record of this Run, and otherwise the first job's."""
    jobs = sorted(jobs, key=lambda row: row.objective)
    found = recorded_coordinator_homes(jobs[0].repository.rpartition('/')[2], run_id, holder)
    if not found and len(jobs) > 1:
        for row in jobs:
            worktree = _normalize_coordinator_worktree(row.worktree)
            with contextlib.suppress(ValueError):       # A folder whose name OS refuses holds no record.
                if worktree and any(_valid_coordinator_record(record) and record.get('run') == run_id
                                    for _, record in _coordinator_receipts(worktree, '.coordinator')):
                    found[str(worktree)] = row.objective
    if len(found) > 1:
        raise _hold_seat('coordinator_home_ambiguous', 'Launch records of this Run name several folders: ' + ', '.join(sorted(found)))
    home, started_for = next(iter(found.items()), (jobs[0].worktree, None))
    return coordinator_first_job(jobs, home, started_for, branch=_worktree_live_branch(worktrees, home)), home


def coordinator_first_job(jobs, home, started_for, *, branch=None):
    """The job a coordinator with several is named by: the one matching its folder's live branch, else started_for, else one in its folder."""
    home_norm = os.path.normpath(home) if home else None
    in_home = [row for row in jobs if home_norm and os.path.normpath(row.worktree or '') == home_norm]
    live_branch = _norm_branch(branch)
    if live_branch and in_home:
        on_branch = [row for row in in_home if _norm_branch(row.branch) == live_branch]
        if on_branch:
            return next((row for row in on_branch if row.objective == started_for), on_branch[0])
    return next((row for row in jobs if row.objective == started_for), None) or (in_home[0] if in_home else jobs[0])


def recover_restored_coordinators(native, *, effect_check=None, on_item=None, begun=(), note_begun=None,
                                  proc=pathlib.Path('/proc'), deadline=None, skip_labels=frozenset(),
                                  prior_items=()) -> dict:
    """Bring coordinators back on their own Runs after a restart, fenced and associated.

    One item per coordinator, which is one Run with every open objective on it (`same_seat` names the others): `back` or `fresh` only with `fenced` and `associated` both proved from live reads, else `held` with the
    reason. Objectives whose Run ended are left out. One on hold is never restarted, one that waits only while its tab is
    there, or an earlier try of this recovery had begun with it: `begun` names those Runs, `note_begun` saves one.
    At most COORDINATORS_AT_ONCE run at the same time, each with a native guard of its own, so one unproved read stops
    only its own seat. `effect_check` is asked before each write, in Orca and on disk; once it refuses, no further seat
    begins and `fenced` names why. `on_item` hears of each seat as soon as it is settled."""
    import collections
    from concurrent.futures import ThreadPoolExecutor

    import om_admin
    import om_core as c
    import om_pod_reads
    import om_seat_report as sr
    from om_admin_fam_pod import worktree_inventory_snapshot
    from om_roles_thin import RoleProblem, answers_noted, writes_checked

    adapter = answers_noted(writes_checked(native, effect_check))
    guard = sr._NativeGuard(adapter)
    out = {'ok': False, 'state': 'failed', 'items': [], 'errors': [], 'old_workers': []}
    worktrees, runtime, problem = worktree_inventory_snapshot(guard)
    workers = None
    if worktrees is not None:
        workers, problem = sr._active_workers_by_handle(guard, runtime)
    unread = workers is None
    if workers is not None:
        try:
            rows = [row for row in guard.pod_objectives() if not om_pod_reads.FOLDER_NAMESPACE.fullmatch(row.repository)]
        except (om_pod_reads.Problem, OSError, ValueError) as error:
            workers, problem = None, str(error) or type(error).__name__
    if workers is None:
        out['errors'].append(str(problem or 'inventory_unavailable'))
        out['waiting'] = unread or bool(adapter.unanswered)     # No seat was looked at, so each one still waits.
        return out
    out['old_workers'] = workers['old']
    view = {
        'runtime': runtime, 'worktrees': worktrees, 'workers': workers, 'deadline': deadline,
        'project': lambda row: row.repository.rpartition('/')[2], 'eligibility': {}, 'begun': begun, 'note_begun': note_begun,
    }
    prior_by_label = {item['label']: dict(item) for item in prior_items if isinstance(item, dict) and item.get('label')}

    by_run = collections.defaultdict(list)
    for row in rows:
        by_run[row.run if row.problem is None and row.run else object()].append(row)

    def place(jobs):
        """Read one coordinator's Run and its folder; what cannot be read is held when its turn comes."""
        seat = types.SimpleNamespace(jobs=jobs, row=jobs[0], home=jobs[0].worktree, run=None, problem=None,
                                     native=answers_noted(adapter))
        if jobs[0].problem is None and jobs[0].run:
            try:
                seat.run = sr._read_run(sr._NativeGuard(seat.native), jobs[0].run, runtime, {})
                seat.row, seat.home = _coordinator_home(
                    jobs, jobs[0].run, seat.run.get('coordinator_handle'), worktrees=worktrees)
            except (RoleProblem, om_admin.Refusal, Refused, OSError, ValueError, KeyError, TypeError,
                    subprocess.TimeoutExpired) as held:
                seat.problem = held     # It holds this seat when its turn comes, never the others.
        return seat

    def recover(seat):
        if out.get('fenced'):
            return None
        began, native, row = time.monotonic(), seat.native, seat.row
        c.UNANSWERED.set(native.unanswered)     # This thread may have placed another seat, whose list is not this one's.
        item = {'label': f"coordinator {view['project'](row)}/{row.objective}", 'worktree': seat.home,
                'objective': row.objective, 'run': row.run, 'status': 'held', 'fenced': False, 'associated': False}
        if others := sorted(job.objective for job in seat.jobs if job is not row):
            item['same_seat'] = others
        if item['label'] in skip_labels and item['label'] in prior_by_label:
            return prior_by_label[item['label']]
        if deadline is not None and time.monotonic() >= deadline:
            item.update(code='recovery_time_limit', waiting=True, seconds=0.0,
                        message='Recovery reached its time limit before this seat was checked.')
            if on_item:
                on_item(item)
            return item
        try:
            if not _recover_coordinator(native, sr._NativeGuard(native), row, view, item, placed=seat,
                                        effect_check=effect_check, proc=proc):
                return None
        except (RoleProblem, om_admin.Refusal) as held:
            item.update(code=held.code, message=str(held),
                        waiting=getattr(held, 'outcome', '') == 'waiting' or held.code in _COORDINATOR_WAITS)
            if isinstance(held, om_admin.Refusal):
                out['fenced'] = held.code
        except Refused as held:
            item.update(code=held.code, message=held.detail or REFUSAL_HINTS.get(held.code) or held.code,
                        waiting=held.code in _COORDINATOR_WAITS or getattr(held.__cause__, 'outcome', '') == 'waiting')
        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
            item.update(code='coordinator_recovery_error', message=f'{type(error).__name__}: {error}'[:200])
        if item['status'] == 'held' and native.unanswered:
            item['waiting'] = True
        item['seconds'] = time.monotonic() - began
        if on_item:
            on_item(item)
        return item

    with ThreadPoolExecutor(max_workers=COORDINATORS_AT_ONCE) as pool:
        seats = list(pool.map(place, by_run.values()))
        view['homes'] = collections.Counter(
            os.path.normpath(seat.home or '') for seat in seats if seat.run and seat.run['state'] != 'ended')
        out['items'] = [item for item in pool.map(recover, seats) if item is not None]
    out.update(state='ran', ok=not out.get('fenced') and all(item['status'] in ('back', 'fresh') for item in out['items']))
    return out


def prepare_quota_resume(worktree, *, objective, refused_reason, refused_agent, prior_handle=None,
                         prior_route=None, reserved_tier=None, trigger=None, run_id=None, native=None,
                         pod_status_reader=None, pod_config_reader=None, quota_reader=None,
                         claude_reader=None, now=None, seen=()):
    """Owner-unit half of monitor-triggered quota fallback: select next #863 step, retire prior pane, launch replacement."""
    import om_agents
    import om_quota_handoff as qh
    from om_redact import sanitize
    from om_roles_thin import agent_executable

    wt = _normalize_coordinator_worktree(str(worktree))
    if wt is None:
        raise Refused('coordinator_launch_unproved', detail='Invalid coordinator worktree path.')
    try:
        project, _ = direct_worktree(wt)
    except (ValueError, KeyError, TypeError):
        raise Refused('coordinator_launch_unproved', detail='Invalid coordinator worktree path.') from None
    if not _is_registered_repo(project):
        raise Refused('coordinator_launch_unproved', detail='Worktree repository is not registered.')
    if not isinstance(objective, str) or not objective.strip():
        raise Refused('coordinator_objective_missing', detail='Missing objective id for quota fallback resume.')
    objective_id = objective.strip()
    if not isinstance(refused_agent, str) or not refused_agent.strip():
        raise Refused('coordinator_refused_provider_unknown', detail='Missing refused provider for quota fallback.')
    norm_agent = om_agents.normalize(refused_agent.strip())
    if not om_agents.is_agent(norm_agent):
        raise Refused('coordinator_refused_provider_unknown', detail='Unsupported refused provider for quota fallback.')
    full_reason = sanitize(' '.join(str(refused_reason or '').split()))[0][:1024]
    clean_reason = full_reason[:240]
    refusal_kind = qh.classify_coordinator_refusal(full_reason) if full_reason else None
    if refusal_kind is None:
        raise Refused(
            'coordinator_non_quota_failure',
            detail='Refusal reason does not indicate provider quota loss or a supported content refusal.',
        )
    inferred_agent = (
        qh.content_refusal_provider(full_reason)
        if refusal_kind == 'content_refusal'
        else _infer_refusal_reason_provider(full_reason)
    )
    if inferred_agent is not None and inferred_agent != norm_agent:
        raise Refused(
            'coordinator_refused_provider_mismatch',
            detail=f'Refused provider {norm_agent} contradicts refusal reason for {inferred_agent}.',
        )
    if prior_handle is not None and (not isinstance(prior_handle, str) or not HANDLE.fullmatch(prior_handle)):
        raise Refused('coordinator_launch_unproved', detail='Invalid prior coordinator terminal handle.')
    if refusal_kind == 'content_refusal' and prior_handle is None:
        raise Refused(
            'coordinator_active',
            detail='Content-refusal handoff requires a connected, idle, holder-matched live coordinator pane.',
        )

    with _coordinator_worktree_lock(wt):
        status = None
        status_reader = (
            pod_status_reader
            if callable(pod_status_reader)
            else ((lambda w: _read_worktree_pod_status(w, objective=objective_id))
                  if refusal_kind == 'content_refusal' else None)
        )
        if callable(status_reader):
            try:
                status = status_reader(wt)
            except (OSError, ValueError, Refused, subprocess.TimeoutExpired):
                raise Refused('coordinator_objective_missing', detail='Could not verify objective status.') from None
            if (not isinstance(status, dict) or status.get('state') != 'open'
                    or status.get('objective') != objective_id):
                raise Refused('coordinator_objective_missing', detail='Objective is no longer open to resume.')
        status_run = (
            status.get('run').strip()
            if isinstance(status, dict) and isinstance(status.get('run'), str) and status.get('run').strip()
            else None
        )
        req_run = run_id.strip() if isinstance(run_id, str) and run_id.strip() else None
        if status is not None and req_run is not None and status_run != req_run:
            raise Refused(
                'coordinator_active',
                detail=f'Objective {objective_id} Run changed ({req_run} -> {status_run or "none"}); refusing stale close.',
            )
        matched_stored = _stored_coordinator_receipt_route(wt, prior_handle) if prior_handle is not None else None
        latest_stored = _latest_stored_coordinator_receipt_route(wt) if matched_stored is None else None
        matched_for_tier = matched_stored
        if matched_for_tier is None and latest_stored is not None:
            if prior_route is None or (isinstance(prior_route, dict) and dict(latest_stored) == dict(prior_route)):
                matched_for_tier = latest_stored
        effective_prior = prior_route or matched_stored or latest_stored
        rec_reserved_tier = (
            _route_reserved_tier(matched_for_tier)
            or (reserved_tier if reserved_tier in ('standard', 'complex') else None)
            or _route_reserved_tier(prior_route)
        )
        selection = select_coordinator_recovery_route(
            effective_prior,
            reserved_tier=rec_reserved_tier,
            refused_agents=(norm_agent,),
            refusal_kind=refusal_kind,
            now=now,
            pod_config_reader=pod_config_reader,
            quota_reader=quota_reader,
            claude_reader=claude_reader,
        )
        selected_route = selection['selected']
        if selected_route['agent'] == norm_agent:
            raise Refused(
                'coordinator_no_eligible_route',
                detail=f'Refusing to restart refused provider {selected_route["agent"]}.',
            )
        executable = agent_executable(selected_route['agent'])
        if selected_route['agent'] == 'antigravity':
            _preflight_coordinator_agy(wt, executable)
        # A pane that Orca restored has no record of its own yet, so the Run's holder comes first, as in resume_coordinator.
        lead_holder = _run_coordinator_holder(run_id, native=native) or prior_handle
        # Re-verify under lock right before closing prior_handle (prevents active-pane displacement / duplicates).
        try:
            list_reply = _local_call(native, 'terminal', 'list', '--worktree', 'path:' + str(wt),
                                     timeout=COORDINATOR_RECEIPT_CALL_TIMEOUT)
        except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
            raise Refused('coordinator_launch_unproved', detail='Could not recheck worktree terminals under lock.') from None
        raw_terms = list_reply.get('terminals') if isinstance(list_reply, dict) and isinstance(list_reply.get('terminals'), list) else []
        for item in raw_terms:
            if not isinstance(item, dict):
                continue
            other_h = item.get('handle')
            if (not isinstance(other_h, str) or not HANDLE.fullmatch(other_h)
                    or other_h == prior_handle
                    or item.get('executionHostId') != 'local'
                    or item.get('connected') is not True
                    or item.get('orphaned') is True
                    or item.get('worktreePath') != str(wt)):
                continue
            if _read_active_coordinator_handoff(wt, item) is not None:
                raise Refused('coordinator_active', detail=f'Another coordinator pane {other_h} is already booting in this worktree.')
        if prior_handle is not None:
            try:
                shown = _local_call(native, 'terminal', 'show', '--terminal', prior_handle,
                                    timeout=COORDINATOR_RECEIPT_CALL_TIMEOUT)
                term_raw = shown.get('terminal') if isinstance(shown, dict) else None
                binding = coordinator_terminal_binding(term_raw)
            except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
                raise Refused('coordinator_active', detail=f'Prior coordinator pane {prior_handle} could not be re-verified.') from None
            if (binding['handle'] != prior_handle
                    or binding['worktreePath'] != str(wt)
                    or term_raw.get('connected') is not True
                    or term_raw.get('orphaned') is True):
                raise Refused('coordinator_active', detail=f'Prior coordinator pane {prior_handle} no longer belongs to this worktree.')
            if _read_active_coordinator_handoff(wt, term_raw) is not None or not (
                    _terminal_is_idle(prior_handle, native=native, term_raw=term_raw)
                    or (refusal_kind == 'quota_refusal'
                        and _quota_dead_banner(term_raw, norm_agent, native=native) is not None)):
                raise Refused('coordinator_active', detail=f'Prior coordinator pane {prior_handle} is active or booting.')
            if refusal_kind == 'content_refusal':
                proof = _verify_content_refusal_close_boundary(
                    wt, prior_handle, expected_agent=norm_agent, run_id=status_run,
                    term_raw=term_raw, native=native,
                )
                if callable(status_reader):
                    _recheck_open_objective_at_close(
                        wt, objective_id, expected_run=status_run, status_reader=status_reader,
                    )
                _verify_content_refusal_close_boundary(
                    wt, prior_handle, expected_agent=norm_agent, run_id=status_run,
                    expected_proof=proof, native=native,
                )
            # Before the running seat closes: a refusal here leaves it alone.
            _require_seen_tabs(wt, lambda *words: _local_call(native, *words, timeout=COORDINATOR_RECEIPT_CALL_TIMEOUT),
                               {*seen, prior_handle})
            try:
                _local_call(native, 'terminal', 'close', '--terminal', prior_handle,
                            timeout=COORDINATOR_RECEIPT_CALL_TIMEOUT)
            except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired) as exc:
                raise Refused(
                    'coordinator_replace_failed',
                    detail=f'Failed to close prior coordinator pane {prior_handle}: {type(exc).__name__}',
                ) from None
        from om_roles_thin import coordinator_route_tier
        launch_reserved_tier = (
            rec_reserved_tier
            if (rec_reserved_tier in ('standard', 'complex')
                and rec_reserved_tier != coordinator_route_tier(selected_route))
            else None
        )
        try:
            launched = _launch_coordinator_pane(
                wt, selected_route, executable=executable, exception_card=None,
                reserved_tier=launch_reserved_tier, objective=objective_id, run=run_id,
                lead_run=recorded_lead_run(wt, lead_holder, objective_id=objective_id, run_id=run_id),
                native=native, preflight_agy=False, seen={*seen, *filter(None, (prior_handle,))},
            )
        except Refused as exc:
            if prior_handle is not None:
                prior_note = f'Prior coordinator pane {prior_handle} was closed before replacement launch failed'
                extra = f': {exc.detail}' if exc.detail else f' ({exc.code}).'
                raise Refused(exc.code, detail=prior_note + extra) from None
            raise
        resolved_reserved_tier = (
            selection.get('reserved_tier')
            if isinstance(selection, dict) and selection.get('reserved_tier') in ('standard', 'complex')
            else (rec_reserved_tier if rec_reserved_tier in ('standard', 'complex') else None)
        )
        return {
            **launched,
            'ok': True,
            'objective': objective_id,
            'prior_route': dict(prior_route) if isinstance(prior_route, dict) else None,
            'prior_terminal': prior_handle,
            'handoff_reason': refusal_kind,
            'refusal_reason': clean_reason,
            'selection': selection,
            **({'reserved_tier': resolved_reserved_tier} if resolved_reserved_tier is not None else {}),
            'resume_command': f'pod resume --objective {objective_id}',
        }


def _title_owned_coordinator_pane(handle, desired, *, current=None, native=None,
                                  timeout=COORDINATOR_RECEIPT_CALL_TIMEOUT):
    """Title ONLY a newly launched Coordinator pane owned by this start; never reads env or repairs other panes."""
    if not isinstance(handle, str) or not HANDLE.fullmatch(handle) or not isinstance(desired, str) or not desired:
        return None
    if current == desired:
        return desired
    _local_call(native, 'terminal', 'rename', '--terminal', handle, '--title', desired, timeout=timeout)
    return desired


def _coordinator_tab_title(project, route, display, exception_card=None):
    from om_orca_names import is_branch_slug, raw_name, tab_title

    workspace = display if display and not is_branch_slug(display) and not raw_name(display) else None
    return tab_title('coordinator', model=route['model'], effort=route['effort'], repo=project, workspace=workspace,
                     exception_card=exception_card)


class OrcaUnanswered(ValueError):
    """Orca did not say whether it did this: a timeout, an outage, or another runtime's reply."""


def _start_coordinator_in_pane(worktree, binding, route, executable, title, *, call, fail_code,
                               exception_card=None, before_effect=None, effect_check=None, adapter=None, proc=None,
                               seen=None, **bound):
    """Stage the pane's single-use handoff and type the one command that consumes it.

    `before_effect` gets the pane's binding and may still stop the start; `effect_check` is the caller's authority.
    Another coordinator tab, asleep or live, stops it before the command: one that woke or opened since the close. With
    `seen` any tab outside it does (`_require_seen_tabs`).
    A start Orca refused takes its handoff back. An unanswered guarded recovery start keeps its pane and handoff:
    the command may be running, its receipt settles that, and the handoff expires by itself."""
    from om_roles_thin import RoleProblem

    ticket, refused = secrets.token_hex(16), None
    try:
        if seen is not None:
            _require_seen_tabs(worktree, call, {*seen, binding['handle']})
        elif beside := [row['handle'] for row, _ in _old_coordinator_tabs(
                worktree, call, keep={binding['handle']}, adapter=adapter, proc=proc)]:
            refused = _start_refused(RoleProblem('held', 'coordinator_active', 'beside ' + ', '.join(beside) + '.'))
    except Refused as problem:
        refused = problem
    except RoleProblem as problem:
        refused = _start_refused(problem)
        refused.__cause__ = problem
    if before_effect:       # Asked for a refused start too: it proves that the new, empty pane may be closed again.
        before_effect(binding)
    if refused is not None:
        raise refused
    staged = _write_coordinator_handoff(
        coordinator_handoff_path(worktree, binding['handle']), binding, route, executable, title,
        ticket=ticket, worktree=worktree, exception_card=exception_card, effect_check=effect_check, **bound)
    if staged is None:
        raise Refused(fail_code)
    command = shlex.join([
        '/usr/bin/python3', '-I', '/usr/local/lib/om/bin/om-coordinator-launch', 'start', '--launch-ticket', ticket,
        *(['--exception', exception_card] if exception_card is not None else []),
        route['agent'], route['model'], route['effort'],
    ])
    try:
        sent = call('terminal', 'send', '--terminal', binding['handle'], '--text', command, '--enter')
        row = sent.get('send') if isinstance(sent, dict) else None
        if not isinstance(row, dict) or row.get('handle') != binding['handle'] or row.get('accepted') is not True:
            raise Refused(fail_code)
    except BaseException as problem:
        if (before_effect is not None or bound.get('resume_session')) and isinstance(
                problem, (OrcaUnanswered, subprocess.TimeoutExpired)):
            return
        _remove_coordinator_launch(staged[0], expected_payload=staged[1])
        raise


def _launch_coordinator_pane(worktree, route, *, executable, exception_card=None,
                             route_switch=None, reserved_tier=None, step_tier=None, resume_session=None,
                             objective=None, run=None, lead_run=None, native=None, timeout=COORDINATOR_RECEIPT_TIMEOUT,
                             preflight_agy=True, before_effect=None, effect_check=None, adapter=None,
                             record_close=None, proc=None, seen=None):
    """Create a fresh Orca Coordinator pane, title it at create time, stage a single-use handoff, and start it.

    The only function that opens a coordinator tab, so the coordinator's old tabs are closed here first. A unit of Watch
    cannot prove a tab ended, because it sees no process: it passes `seen`, the tabs here that Watch itself looked at.
    `before_effect` runs right before the pane is created, with None, and again with its binding before it starts."""
    import om_admin
    import om_core as c
    from om_orca_names import (
        fetch_issue_title,
        generic_issue_number,
        is_generic_issue_display_name,
        issue_display_name,
    )

    fail_code = 'coordinator_exception_receipt_unproved' if exception_card is not None else 'coordinator_launch_unproved'
    if not valid_coordinator_route(route):
        raise Refused(fail_code)
    reserved_detail = reserved_role_worktree_reason(worktree, check_git=True)
    if reserved_detail is not None:
        raise Refused('reserved_role_worktree', detail=reserved_detail)
    try:
        project, task = direct_worktree(worktree)
        if not _is_registered_repo(project):
            raise Refused(fail_code)
        owner_uid = c.uidgid()[0]
        resolved_exe = _resolve_coordinator_executable(route['agent'], executable, owner_uid=owner_uid)
    except Refused:
        raise Refused(fail_code) from None
    except (OSError, ValueError, KeyError, TypeError):
        raise Refused(fail_code) from None
    if preflight_agy and route['agent'] == 'antigravity':
        _preflight_coordinator_agy(worktree, executable)

    deadline = time.monotonic() + float(timeout)

    def bounded_orca(*argv):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Refused(fail_code)
        return _local_call(native, *argv, timeout=min(COORDINATOR_RECEIPT_CALL_TIMEOUT, remaining))

    wt_reply = bounded_orca('worktree', 'show', '--worktree', 'path:' + str(worktree))
    wt_row = wt_reply.get('worktree') if isinstance(wt_reply, dict) else None
    if (not isinstance(wt_row, dict)
            or wt_row.get('hostId') != 'local'
            or wt_row.get('isMainWorktree') is not False
            or wt_row.get('path') != str(worktree)
            or not isinstance(wt_row.get('id'), str)
            or not wt_row['id']):
        raise Refused(fail_code)
    reserved_wt = reserved_role_worktree_reason(wt_row.get('path'), branch=wt_row.get('branch'))
    if reserved_wt is not None:
        raise Refused('reserved_role_worktree', detail=reserved_wt)
    display = (wt_row.get('displayName') or '').strip()
    issue_num = generic_issue_number(task)
    if issue_num is not None and is_generic_issue_display_name(display, issue_num):
        issue_title = fetch_issue_title(project, issue_num)
        if issue_title:
            desired_wt = issue_display_name(issue_num, issue_title)
            if desired_wt != display and not is_generic_issue_display_name(desired_wt, issue_num):
                with contextlib.suppress(OSError, ValueError, KeyError, TypeError, Refused, subprocess.TimeoutExpired):
                    bounded_orca('worktree', 'set', '--worktree', 'id:' + wt_row['id'], '--display-name', desired_wt)
                    display = desired_wt
    desired = _coordinator_tab_title(project, route, display, exception_card)
    if not desired:
        raise Refused(fail_code)

    caller_handle = os.environ.get('ORCA_TERMINAL_HANDLE')
    if seen is not None:
        _require_seen_tabs(worktree, bounded_orca, seen)
    else:
        _close_old_coordinator_tabs(worktree, project, bounded_orca, adapter=adapter, effect_check=effect_check,
                                    record_close=record_close, proc=proc)
        deadline = time.monotonic() + float(timeout)    # Closing took its own time; the start has all of its own.
    if before_effect:
        before_effect(None)
    created = bounded_orca('terminal', 'create', '--worktree', 'path:' + str(worktree), '--title', desired)
    created_term = created.get('terminal') if isinstance(created, dict) else None
    if not isinstance(created_term, dict):
        raise Refused(fail_code)
    new_handle = created_term.get('handle')
    created_inc = created_term.get('incarnationId')
    if (not isinstance(new_handle, str) or not HANDLE.fullmatch(new_handle)
            or new_handle == caller_handle
            or not isinstance(created_inc, str) or not created_inc):
        raise Refused(fail_code)

    # A Run can claim the new pane after creation. Recovery must prove it may use the pane before closing it too.
    can_close = before_effect is None

    def check_new_pane(binding):
        nonlocal can_close
        before_effect(binding)
        can_close = True

    try:
        shown = bounded_orca('terminal', 'show', '--terminal', new_handle)
        term_raw = shown.get('terminal') if isinstance(shown, dict) else None
        binding = coordinator_terminal_binding(term_raw)
        if (binding['handle'] != new_handle
                or binding['handle'] == caller_handle
                or binding['incarnationId'] != created_inc
                or binding['worktreePath'] != str(worktree)
                or binding['worktreeId'] != wt_row['id']):
            raise Refused(fail_code)
        for key in ('ptyId', 'worktreeId', 'worktreePath', 'tabId', 'leafId'):
            val = created_term.get(key)
            if val is not None and val != binding[key]:
                raise Refused(fail_code)
        if (created_term.get('paneKey') is not None
                and created_term['paneKey'] != binding['tabId'] + ':' + binding['leafId']):
            raise Refused(fail_code)
        if term_raw.get('title') != desired:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Refused(fail_code)
            _title_owned_coordinator_pane(
                new_handle, desired, current=term_raw.get('title'), native=native,
                timeout=min(COORDINATOR_RECEIPT_CALL_TIMEOUT, remaining),
            )
        _start_coordinator_in_pane(
            worktree, binding, route, resolved_exe, desired, call=bounded_orca, fail_code=fail_code,
            exception_card=exception_card, route_switch=route_switch, reserved_tier=reserved_tier,
            step_tier=step_tier, resume_session=resume_session, objective=objective, run=run,
            lead_run=lead_run, before_effect=check_new_pane if before_effect else None, effect_check=effect_check,
            adapter=adapter, proc=proc, seen=seen,
        )
        return {
            'ok': True,
            'worktree': str(worktree),
            'terminal': dict(binding),
            'title': desired,
            'route': dict(route),
            'exception_card': exception_card,
            **({'route_switch': dict(route_switch)} if route_switch is not None else {}),
            **({'reserved_tier': reserved_tier} if reserved_tier is not None else {}),
        }
    except BaseException as exc:
        closed = False
        if can_close and not isinstance(exc, om_admin.Refusal):
            with contextlib.suppress(Exception):
                _local_call(native, 'terminal', 'close', '--terminal', new_handle,
                            timeout=COORDINATOR_RECEIPT_CALL_TIMEOUT)
                closed = True
        if not closed and getattr(exc, 'nothing_started', False):
            exc.nothing_started = False     # The new tab is still there: an automatic start must not open another one.
            exc.detail = f'{exc.detail} The new empty tab {new_handle} is still open.'
        raise


def _coordinator_exception_approved(card, worktree):
    from om_owner_requests import IDENT, SOCKET
    from om_telegram_relay import exchange

    if not isinstance(card, str) or not IDENT.fullmatch(card):
        return False
    try:
        project, task = direct_worktree(worktree)
        if not _is_registered_repo(project):
            return False
        reply = exchange(SOCKET, {'v': 1, 'op': 'owner.coordinator_exception', 'id': card,
                                  'project': project, 'task': task})
        return reply.get('ok') is True and reply.get('approved') is True
    except (OSError, ValueError, KeyError):
        return False


def _analyst_current_session_matches(binding, process, record):
    from om_orca_restart import _current_claude_session

    session = _analyst_record_session(record)
    return session is not None and (
        record['route']['agent'] != 'claude'
        or _current_claude_session(process, binding['worktreePath']) == session
    )


_ANALYST_RESUME_WAIT_S = 15.0
_ANALYST_RESUME_STEP_S = 1.0
_ANALYST_RESUME_RETRY_CODES = frozenset(('shell_not_idle', 'terminal_list_incomplete'))


def _analyst_attempt_stage(workspace_id):
    try:
        with _analyst_workspace_lock(workspace_id, create=False) as fd:
            attempt = _read_analyst_attempt(fd)
    except (OSError, ValueError, Refused):
        return None
    if not isinstance(attempt, dict) or attempt.get('kind') != 'fence_in_place':
        return None
    return attempt.get('stage')


def _analyst_resume_retryable(result, workspace_id):
    if not result or result.get('ok') is True:
        return False
    items = result.get('items') or ()
    errors = result.get('errors') or ()
    if len(items) == 1 and not errors:
        item = items[0]
        if item.get('status') != 'held' or not item.get('waiting'):
            return False
        code = item.get('code')
        if code == 'analyst_attempt_pending':
            return _analyst_attempt_stage(workspace_id) == 'exiting'
        return (code in _ANALYST_RESUME_RETRY_CODES
                or code == 'analyst_session_live'
                and 'Orca still lists a session' in (item.get('message') or ''))
    if not items and len(errors) == 1:
        return errors[0].get('code') == 'terminal_list_incomplete'
    return False


def _resume_live_analyst_pane(selector, route, *, repo, task, scope, native=None):
    """Bring this Analyst back by the one way: take the tab where it runs, or start it when it sleeps or is gone."""
    if not selector.startswith('id:'):
        raise Refused('analyst_workspace_invalid')
    root = str(_validate_analysts_root_dir())
    fp = analyst_folder_placement(
        native, {'worktreeId': selector[3:], 'worktreePath': root},
        repo=repo, task=task, allow_legacy_display=True,
    )
    scan = scan_folder_analyst_records()
    records = [record for record in scan['records'] if record['workspace_id'] == fp['workspace_id']]
    hold = 'A live pane with the exact recorded Analyst session could not be confirmed.'
    if (not scan['ok'] or len(records) != 1
            or (records[0]['studied_repo'], records[0]['task_slug']) != (repo, task)
            or records[0]['route'] != route or records[0].get('analyst_scope', DEFAULT_ANALYST_SCOPE) != scope):
        raise Refused('analyst_workspace_invalid', detail=hold)
    prior = records[0]
    if _analyst_record_session(prior) is None:
        raise Refused('analyst_workspace_invalid', detail=hold)
    _verify_persisted_folder_objective_binding(
        repository=f"folder-{fp['analysts_project_id']}", obj_id=prior['objective'],
        worktree=root, run_id=prior['run'], workspace_selector=selector,
        workspace_instance_id=fp['workspace_instance_id'],
    )
    deadline = time.monotonic() + _ANALYST_RESUME_WAIT_S
    while True:
        result = _try_auto_relink_analyst(native, fp['workspace_instance_id'], expected_record=prior, live_only=False)
        if not _analyst_resume_retryable(result, fp['workspace_id']):
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(_ANALYST_RESUME_STEP_S, remaining))
    if not result or result.get('ok') is not True or len(result.get('items', ())) != 1:
        if result:
            failures = [item for item in result.get('items', ()) if item.get('status') == 'held']
            failures.extend(result.get('errors', ()))
            if failures:
                failure = failures[0]
                code = failure.get('code') or 'analyst_workspace_invalid'
                reason = failure.get('message') or failure.get('detail')
                if not reason or reason == code:
                    reason = REFUSAL_HINTS.get(code) or hold
                if 'repeat the command' not in reason:
                    reason += ' Check the Analyst tab and repeat the command when it is ready.'
                raise Refused(code, detail=reason)
        raise Refused('analyst_workspace_invalid', detail=hold)
    item = result['items'][0]
    handle = item.get('handle')
    if not isinstance(handle, str) or not HANDLE.fullmatch(handle) or item.get('status') != 'back':
        raise Refused('analyst_workspace_invalid', detail=hold)
    terminal = _local_call(native, 'terminal', 'show', '--terminal', handle, timeout=5).get('terminal')
    record, ident = read_folder_analyst_seat(terminal)
    if (ident is None or ident['workspace_selector'] != selector or not record
            or record['objective'] != prior['objective'] or record['route'] != route
            or _analyst_record_session(record) != _analyst_record_session(prior)
            or not _analyst_current_session_matches(ident['binding'], record['process'], record)):
        raise Refused('analyst_workspace_invalid', detail=hold)
    return {'terminal': handle, 'workspace': selector, 'confirmed': True, 'relinked': item['code'] == 'relinked'}


def _await_analyst_exec_wake(listener, deadline):
    """Return the local peer PID when its close-on-exec connection ends."""
    creds = struct.Struct('3i')
    listener.settimeout(max(0.001, deadline - time.monotonic()))
    peer, _ = listener.accept()
    with peer:
        pid, uid, _ = creds.unpack(peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, creds.size))
        if uid != os.getuid():
            return None
        peer.settimeout(max(0.001, deadline - time.monotonic()))
        return pid if peer.recv(1) == b'' else None


def _exec_analyst_provider(executable, argv, env):
    wake = env.pop(_ANALYST_LAUNCH_WAKE_ENV, '')
    if _HANDOFF_TICKET_RE.fullmatch(wake):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            peer.settimeout(1)
            # The socket is non-inheritable and stays open until exec (or launch failure).
            with contextlib.suppress(OSError):
                peer.connect(_ANALYST_LAUNCH_WAKE_PREFIX + wake)
            return os.execve(executable, argv, env)
    return os.execve(executable, argv, env)


def _capture_analyst_codex_session(record, pane, *, native=None):
    """Codex assigns its UUID at startup. Bind its live footer to the exact launch before a later stop."""
    from om_admin_store import canonical
    from om_roles_thin import RoleProblem, _rebind_read, codex_footer, complete_display_screen, live_terminal

    if record['route']['agent'] != 'codex' or _analyst_record_session(record):
        return
    binding = record['terminal']
    try:
        adapter = native or _LocalOrcaAdapter()
        result, runtime = _rebind_read(adapter, 'terminal', 'read', '--terminal', binding['handle'],
                                        '--screen', '--limit', '2000')
        frame = result.get('terminal')
        if not complete_display_screen(frame, binding['handle']):
            return
        shown, session = codex_footer(frame['tail'][-100:])
        if shown != record['route'] or not session or analyst_terminal_binding(pane) != binding:
            return
        ws = record['workspace_id']
        with _analyst_workspace_lock(ws) as fd:
            _locked_analyst(fd, expected=record)
            fresh = live_terminal(adapter, binding['handle'], runtime)
            if (not fresh or analyst_terminal_binding(fresh) != binding or fresh.get('agentIdentity') != 'codex'
                    or _read_analyst_attempt(fd) is not None or record['boot_id'] != boot_id()
                    or not analyst_provider_matches(record['process'], binding, 'codex', unique_pane=True)):
                return
            _write_owner_analyst_record(_analyst_workspace_status_dir(ws), _analyst_receipt_name(binding),
                                        canonical(dict(record, provider_session=session)), lock_dir_fd=fd)
    except (OSError, ValueError, Refused, RoleProblem, subprocess.TimeoutExpired):
        return  # No proven footer leaves the receipt without a session, never eligible for automatic resume.


def _launch_analyst_pane(selector, startup_shell, route, *, repo, task, dispatcher, scope,
                         topic_title, native=None, replace_terminal=None):
    """Open the Analyst tab, then retire the verified initial shell after native readiness."""
    from om_agents import normalize
    from om_orca_names import tab_title

    if not selector.startswith('id:'):
        raise Refused('analyst_workspace_invalid')
    workspace_path = str(_validate_analysts_root_dir())
    fp = analyst_folder_placement(
        native, {'worktreeId': selector[3:], 'worktreePath': workspace_path}, repo=repo, task=task,
        allow_legacy_display=(replace_terminal is not None),
    )
    workspace = fp['workspace']
    startup = _startup_shell_snapshot(native, startup_shell, workspace)
    if startup_shell is None and replace_terminal is None:
        startup = _discover_startup_shell(native, workspace)
    title = tab_title('analyst', model=route['model'], effort=route['effort'])
    cmd = ['/usr/bin/python3', '-I', '/usr/local/lib/om/bin/om-coordinator-launch', 'start',
           '--role', 'analyst', '--repo', repo, '--task', task, '--dispatcher', dispatcher,
           '--analyst-scope', scope]
    if topic_title is not None:
        cmd += ['--topic-title', topic_title]
    if replace_terminal is not None:
        require_pod_folder_support(pathlib.Path(workspace_path))
        cmd += ['--replace-terminal', replace_terminal]
    cmd.extend(route[key] for key in ('agent', 'model', 'effort'))
    wake = secrets.token_hex(16)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(_ANALYST_LAUNCH_WAKE_PREFIX + wake)
        listener.listen(1)
        command = shlex.join(['/usr/bin/env', _ANALYST_LAUNCH_WAKE_ENV + '=' + wake, *cmd])
        reply = _local_call(native, 'terminal', 'create', '--worktree', selector, '--title', title,
                            '--command', command)
        term = reply.get('terminal')
        handle = term.get('handle') if isinstance(term, dict) else None
        if not isinstance(handle, str) or not HANDLE.fullmatch(handle):
            raise Refused('analyst_terminal_unknown')
        result = {'terminal': handle, 'workspace': selector, 'confirmed': False, 'startup_shell_closed': False}
        if startup != (None, None):
            result['startup_shell_kept_reason'] = 'analyst_launch_unconfirmed'
        deadline = time.monotonic() + ANALYST_LAUNCH_READY_SECONDS
        try:
            peer_pid = _await_analyst_exec_wake(listener, deadline)
        except OSError:
            return result
        if peer_pid is None:
            return result

    # A wake alone also occurs if exec fails. Confirm the live provider and exact receipt below.
    wait = None
    remaining = max(0.001, deadline - time.monotonic())
    try:
        wait = _local_call(native, 'terminal', 'wait', '--terminal', handle, '--for', 'tui-idle',
                           '--timeout-ms', str(max(1, int(remaining * 1000))), timeout=remaining + 5).get('wait')
    except (OSError, ValueError, Refused, subprocess.SubprocessError):
        pass
    try:
        live = _local_call(native, 'terminal', 'show', '--terminal', handle, timeout=5).get('terminal')
        if not isinstance(live, dict):
            return result
        rec, ident = read_folder_analyst_seat(live)
        if (ident is None or ident['handle'] != handle or ident['workspace_selector'] != selector
                or live['incarnationId'] != term.get('incarnationId')
                or rec['process']['pid'] != peer_pid
                or (rec['studied_repo'], rec['task_slug']) != (repo, task)
                or normalize(rec['route']['agent']) != normalize(route['agent'])
                or any(rec['route'][key] != route[key] for key in ('model', 'effort'))):
            return result
    except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.SubprocessError):
        return result
    _capture_analyst_codex_session(rec, live, native=native)
    result['confirmed'] = True
    if not isinstance(wait, dict) or wait.get('satisfied') is not True or wait.get('blockedReason'):
        if startup != (None, None):
            result['startup_shell_kept_reason'] = 'analyst_idle_unconfirmed'
        return result
    result['startup_shell_closed'], reason = _close_startup_shell(native, startup, workspace, ident['binding'])
    if reason is None:
        result.pop('startup_shell_kept_reason', None)
    else:
        result['startup_shell_kept_reason'] = reason
    return result


def claude_seat_settings(seat, route, project, projection, *, topic=None):
    """One catalog for direct Claude launches and their readback, including the seat status callback."""
    from om_roles_thin import statusline_settings

    settings = statusline_settings(dict(projection, project=project), topic=topic)
    policy = ROLE_BROWSER_POLICY[seat]
    if '--strict-mcp-config' not in policy['claude_fences']:
        settings['permissions'] = {'deny': ['mcp__' + server for server in ROLE_DENIED_MCP_SERVERS
                                            if server not in policy['servers']]}
    return settings


def _claude_seat_argv(executable, seat, route, project, projection, session, *, topic=None, resume=False):
    """A direct seat's fenced Claude invocation, on a new conversation or resuming exactly this one."""
    settings = claude_seat_settings(seat, route, project, projection, topic=topic)
    return [executable, '--model', route['model'], '--effort', route['effort'],
            '--settings', json.dumps(settings, sort_keys=True), '--resume' if resume else '--session-id', session,
            *role_mcp_flags(seat, 'claude')]


def start(args):
    """Start a coordinator or an explicitly selected Analyst in its Orca terminal."""
    from om_lead_tasks import excluded
    from om_roles_thin import agent_executable

    analyst = args[:2] == ['--role', 'analyst']
    dispatcher_role = 'director'
    analyst_scope = DEFAULT_ANALYST_SCOPE
    analyst_repo = None
    analyst_task = None
    analyst_topic_title = None
    analyst_workspace = None
    analyst_recovery = None
    startup_shell = None
    replace_terminal = None
    seen_flags = set()
    mcp = None
    scope = None
    exception_card = None
    worktree_arg = None
    launch_ticket = None
    auto_route = False
    if analyst:
        args = args[2:]
        for token in args:
            if token in ('--parent', '--parent-worktree') or token.startswith(('--parent=', '--parent-worktree=')):
                _print_refusal(
                    'analyst_workspace_invalid',
                    role='Analyst',
                    detail='Analysts run in non-root workspaces of the Analysts folder project; --parent path:LEAD or DIRECTOR is refused.',
                )
                return HELD
        while args:
            if args[:1] == ['--dispatcher'] and len(args) >= 2 and args[1] in ('director', 'lead') and '--dispatcher' not in seen_flags:
                seen_flags.add('--dispatcher')
                dispatcher_role = args[1]
                args = args[2:]
            elif args[:1] == ['--analyst-scope'] and len(args) >= 2 and args[1] in ANALYST_SCOPES and '--analyst-scope' not in seen_flags:
                seen_flags.add('--analyst-scope')
                analyst_scope = args[1]
                args = args[2:]
            elif args[:1] == ['--repo'] and len(args) >= 2 and '--repo' not in seen_flags:
                seen_flags.add('--repo')
                analyst_repo = args[1]
                args = args[2:]
            elif args[:1] == ['--task'] and len(args) >= 2 and '--task' not in seen_flags:
                seen_flags.add('--task')
                analyst_task = args[1]
                args = args[2:]
            elif args[0] == '--worktree' and len(args) >= 2 and analyst_workspace is None:
                analyst_workspace = args[1]
                args = args[2:]
            elif args[0] == '--startup-shell' and len(args) >= 2 and startup_shell is None:
                startup_shell = args[1]
                args = args[2:]
            elif args[0] == '--fence-in-place' and analyst_recovery is None:
                analyst_recovery = 'fence-in-place'
                args = args[1:]
            elif args[0] == '--launch-ticket' and len(args) >= 2 and launch_ticket is None:
                launch_ticket = args[1]
                args = args[2:]
            elif args[0] in ('--resume', '--relaunch') and analyst_recovery is None:
                analyst_recovery = args[0][2:]
                args = args[1:]
            elif args[0] == '--replace-terminal' and len(args) >= 2 and replace_terminal is None:
                replace_terminal = args[1]
                args = args[2:]
            elif args[0] == '--topic-title':
                if (analyst_topic_title is not None or len(args) < 2 or args[1].startswith('--')
                        or not valid_analyst_topic_title(args[1])):
                    print('Use --topic-title once with one printable, nonsecret title of 1 to 120 characters '
                          'without surrounding whitespace.', file=sys.stderr)
                    return USAGE
                analyst_topic_title = args[1]
                args = args[2:]
            else:
                break
        if (analyst_repo is None or analyst_task is None
                or (analyst_recovery is not None and (startup_shell is not None or analyst_topic_title is not None))
                or (analyst_recovery in ('relaunch', 'fence-in-place') and analyst_workspace is not None)
                or ((analyst_recovery == 'fence-in-place') != (launch_ticket is not None))
                or (startup_shell is not None
                    and (analyst_workspace is None or not HANDLE.fullmatch(startup_shell)))
                or (replace_terminal is not None and (
                    not HANDLE.fullmatch(replace_terminal) or startup_shell is not None
                    or analyst_topic_title is not None or analyst_recovery is not None
                ))):
            print('Usage: om-coordinator-launch start [--role analyst --repo REPO --task TASK '
                  '[--worktree ID_SELECTOR [--startup-shell HANDLE]] '
                  '[--topic-title TITLE | --replace-terminal HANDLE | --resume | --relaunch] '
                  '[--dispatcher director|lead] [--analyst-scope single-repo|cross-repo|host-wide]] '
                  '[--mcp|--no-mcp] [--scope none|readonly|full] AGENT MODEL EFFORT',
                  file=sys.stderr)
            return USAGE
    while args:
        if args[0] == '--no-mcp':
            mcp = False
            args = args[1:]
        elif args[0] == '--mcp':
            mcp = True
            args = args[1:]
        elif args[0] == '--scope' and len(args) >= 2 and args[1] in BROWSER_SCOPES:
            scope = args[1]
            args = args[2:]
        elif args[0] == '--exception' and len(args) >= 2 and not analyst and exception_card is None:
            exception_card = args[1]
            args = args[2:]
        elif args[0] == '--worktree' and len(args) >= 2 and not analyst and worktree_arg is None and launch_ticket is None:
            worktree_arg = args[1]
            args = args[2:]
        elif args[0] == '--launch-ticket' and len(args) >= 2 and not analyst and launch_ticket is None and worktree_arg is None:
            launch_ticket = args[1]
            args = args[2:]
        elif args[0] == '--auto' and not analyst and not auto_route:
            auto_route = True
            args = args[1:]
        else:
            break
    target_worktree = _normalize_coordinator_worktree(worktree_arg) if worktree_arg is not None else None
    use_auto = (not analyst and target_worktree is not None and len(args) == 0)
    if ((auto_route and (analyst or len(args) != 0 or target_worktree is None or exception_card is not None))
            or (use_auto and exception_card is not None)):
        print('Usage: om-coordinator-launch start --worktree WT [--auto] [--no-mcp] [--scope none]', file=sys.stderr)
        return USAGE
    # A coordinator starts only through the one function that opens its tab: by --worktree, or by that tab's own ticket.
    if not analyst and worktree_arg is None and launch_ticket is None and len(args) == 3 and not args[0].startswith('-'):
        print('No coordinator was started: it only starts in a new tab of its own worktree. Use: '
              f'om-coordinator-launch start --worktree WORKTREE {shlex.join(args)}', file=sys.stderr)
        return USAGE
    if (not use_auto and (len(args) != 3 or args[0].startswith('-'))
            or (worktree_arg is not None and target_worktree is None)
            or (not analyst and worktree_arg is None and launch_ticket is None)
            or (launch_ticket is not None and _HANDOFF_TICKET_RE.fullmatch(launch_ticket) is None)):
        print('Usage: om-coordinator-launch start [--role analyst --repo REPO --task TASK '
              '[--topic-title TITLE] [--dispatcher director|lead] [--analyst-scope single-repo|cross-repo|host-wide]] '
              '[--worktree WT] [--auto] [--mcp|--no-mcp] [--scope none|readonly|full] '
              '[AGENT MODEL EFFORT]',
              file=sys.stderr)
        return USAGE
    selection = None
    if use_auto:
        agent = 'coordinator'
        model = ''
        effort = ''
    else:
        agent, model, effort = args
        if (excluded(agent, model) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,119}', model)
                or analyst and len(model) > 100
                or effort not in ('low', 'medium', 'high', 'xhigh', 'max')):
            role = 'Analyst' if analyst else 'coordinator'
            print(f'Choose a supported {role} model and effort. Haiku and Luna routes are refused.',
                  file=sys.stderr)
            return USAGE
    diagnostic = None
    agy_seat = None
    try:
        import om_agents
        worktree = target_worktree if target_worktree is not None else pathlib.Path.cwd()
        seat = 'analyst' if analyst else 'coordinator'
        if seat == 'coordinator':
            reserved_detail = reserved_role_worktree_reason(worktree, check_git=True)
            if reserved_detail is not None:
                raise Refused('reserved_role_worktree', detail=reserved_detail)
        browser_env = role_browser_env(seat)
        if mcp is True or scope not in (None, browser_env['OM_BROWSER_SCOPE']):
            raise Refused('seat_browser_scope_fixed')
        route = None if use_auto else {'agent': om_agents.normalize(agent), 'model': model, 'effort': effort}
        if analyst_recovery == 'resume' and analyst_workspace is None and route['agent'] != 'claude':
            raise Refused('analyst_workspace_invalid', detail='Exact-session recovery requires a proved Claude session.')
        if exception_card is not None:
            if analyst or route['agent'] == 'codex':
                return USAGE
            if not _coordinator_exception_approved(exception_card, worktree):
                raise Refused('coordinator_exception_required')
        if analyst_workspace is not None:
            if analyst_recovery == 'resume':
                result = _resume_live_analyst_pane(
                    analyst_workspace, route, repo=analyst_repo, task=analyst_task, scope=analyst_scope,
                )
            else:
                result = _launch_analyst_pane(
                    analyst_workspace, startup_shell, dict(agent=agent, model=model, effort=effort),
                    repo=analyst_repo, task=analyst_task, dispatcher=dispatcher_role, scope=analyst_scope,
                    topic_title=analyst_topic_title, replace_terminal=replace_terminal,
                )
            print(json.dumps(result, sort_keys=True))
            return 0 if result['confirmed'] else HELD
        if target_worktree is not None:
            from om_roles_thin import coordinator_route_tier, is_named_standard_sol

            with _coordinator_worktree_lock(worktree):
                existing_run_id = _worktree_open_objective_run(worktree, include_unbound=True, check_tier=True)
                existing_panes = _worktree_coordinator_panes(worktree, run_id=existing_run_id)
                if existing_panes or existing_run_id is not None:
                    raise Refused('coordinator_active', detail='Use coordinator resume for this worktree.')
                project, issue_number, tier = _coordinator_worktree_issue(worktree)
                selection = None
                if use_auto:
                    selection = select_coordinator_launch_route(tier=tier)
                    route = selection['selected']
                if issue_number is not None:
                    named_sol_standard = tier == 'standard' and is_named_standard_sol(route)
                    if coordinator_route_tier(route) != tier and not named_sol_standard:
                        raise Refused('coordinator_launch_unproved',
                                      detail=f'The explicit route must belong to the issue’s {tier.title()} tier.')
                    lead_run = None
                    with contextlib.suppress(Refused):
                        lead_run = _verify_repository_lead_caller(project)
                    _ensure_coordinator_lead_parent(worktree, project)
                    result = start_guarded_coordinator(
                        worktree, route, issue_number=issue_number, lead_run=lead_run,
                        target='main',
                        skips=selection.get('skips', ()) if selection else (), exception_card=exception_card,
                        lock_held=True,
                    )
                else:
                    _ensure_coordinator_lead_parent(worktree, project)
                    result = _launch_coordinator_pane(
                        worktree, route, executable=agent_executable(route['agent']), exception_card=exception_card,
                    )
            if selection is not None:
                result['selection'] = selection
            print(json.dumps(result, sort_keys=True))
            return 0 if result.get('ok') else HELD
        executable = agent_executable(agent)
        argv = [executable, '--model', model]
        project = analyst_repo
        projection = {}
        session = None
        topic = None
        if analyst:
            # Enter typed Analysts shared-ROOT folder gate BEFORE any status-path, Claude projection, Run, or Pod call.
            _require_analyst_folder(worktree, repo=analyst_repo, task=analyst_task)
            diagnostic = dict(stage='analysts_root', route=route, dispatcher_role=dispatcher_role,
                              analyst_scope=analyst_scope)
            if agent == 'claude':
                def _build_claude_projection(resolved_project=None, resolved_task=None):
                    nonlocal project, projection, session
                    session = str(uuid.uuid4())
                    proj = resolved_project if resolved_project is not None else analyst_repo
                    tsk = resolved_task if resolved_task is not None else analyst_task
                    project, projection = direct_claude_status(worktree, session, project=proj, task=tsk)
                    return projection
                proj_arg = _build_claude_projection
            else:
                proj_arg = projection
            launch_result = record_analyst_launch(
                worktree, dict(agent=agent, model=model, effort=effort), proj_arg,
                dispatcher_role=dispatcher_role, analyst_scope=analyst_scope,
                repo=analyst_repo, task=analyst_task, topic_title=analyst_topic_title, diagnostic=diagnostic,
                replace_terminal=replace_terminal,
                **({'recovery': analyst_recovery} if analyst_recovery is not None else {}),
                **({'fence_ticket': launch_ticket} if launch_ticket is not None else {}),
            )
            if analyst_recovery is None:
                topic = launch_result
            else:
                topic, recovered_session, recovered_projection = launch_result
                if analyst_recovery in ('resume', 'fence-in-place'):
                    session, projection = recovered_session, recovered_projection
            diagnostic['stage'] = 'exec'
            if agent == 'claude' and session is None:
                session = str(uuid.uuid4())
                project, projection = direct_claude_status(
                    worktree, session, project=analyst_repo, task=analyst_task,
                )
        elif agent == 'claude':
            session = str(uuid.uuid4())
            project, projection = direct_claude_status(worktree, session)
        env = {**os.environ, **browser_env}
        if agent == 'claude':
            argv = _claude_seat_argv(executable, seat, route, project, projection, session, topic=topic,
                                     resume=analyst_recovery in ('resume', 'fence-in-place'))
            remove = (*CLAUDE_REMOVE_ENV, 'CLAUDE_CODE_EFFORT_LEVEL')
            env = {key: value for key, value in env.items() if key not in remove}
        elif agent in ('antigravity', 'agy'):
            argv, agy_env = profile_launch_argv(agent, executable, model, effort, role=seat)
            env.update(agy_env)
            if seat == 'coordinator':
                agy_seat = _stage_coordinator_agy_config(worktree)
                argv += ['--agent', agy_seat['agent_name'], '--settings', agy_seat['settings_json'],
                         '--gemini_dir', str(agy_seat['gemini_dir'])]
            elif analyst:
                argv += _analyst_agy_settings(worktree)
        else:
            argv = [*codex_start_arguments(executable, model, effort), *role_mcp_flags(seat, 'codex')]
        if analyst_recovery == 'fence-in-place':
            env.pop('OM_OWNER_SESSION', None)
            if agent == 'codex' and session:
                argv = [executable, 'resume', session, *argv[1:]]
        import om_send_guard
        env = om_send_guard.seat_env(env)
        if not analyst:
            import om_core as c
            fail_code = ('coordinator_exception_receipt_unproved'
                         if exception_card is not None else 'coordinator_launch_unproved')
            handle = os.environ.get('ORCA_TERMINAL_HANDLE')
            if not isinstance(handle, str) or not HANDLE.fullmatch(handle):
                raise Refused(fail_code)
            try:
                coord_project, _ = direct_worktree(worktree)
                if not _is_registered_repo(coord_project):
                    raise Refused(fail_code)
                owner_uid = c.uidgid()[0]
                resolved_exe = _resolve_coordinator_executable(route['agent'], executable, owner_uid=owner_uid)
                shown = _local_call(None, 'terminal', 'show', '--terminal', handle,
                                    timeout=COORDINATOR_RECEIPT_CALL_TIMEOUT)
                term_raw = shown.get('terminal') if isinstance(shown, dict) else None
                binding = coordinator_terminal_binding(term_raw)
                if (binding['handle'] != handle or binding['worktreePath'] != str(worktree)
                        or not analyst_pane_matches(PROC / str(os.getpid()), binding, unique=True)):
                    raise Refused(fail_code)
            except Refused:
                raise Refused(fail_code) from None
            except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.TimeoutExpired):
                raise Refused(fail_code) from None
            handoff = _consume_coordinator_handoff(
                worktree, handle, launch_ticket,
                binding=binding, route=route, executable=resolved_exe, exception_card=exception_card,
            )
            if handoff is None:
                raise Refused(fail_code)
            if handoff.get('resume_session'):
                session = handoff['resume_session']
                if agent == 'claude':
                    argv = _claude_seat_argv(executable, seat, route, *direct_claude_status(worktree, session), session,
                                             resume=True)
                elif agent == 'codex':
                    argv = [executable, 'resume', session, *argv[1:]]
                else:
                    raise Refused(fail_code)
            receipt = None
            try:
                receipt = record_coordinator_launch(
                    worktree, route, executable=executable, exception_card=exception_card,
                    route_switch=handoff.get('route_switch'),
                    reserved_tier=handoff.get('reserved_tier'),
                    step_tier=handoff.get('step_tier'),
                    provider_session=session,
                    objective=handoff.get('objective'),
                    run=handoff.get('run'),
                    lead_run=handoff.get('lead_run'),
                    expected_binding=handoff['terminal'],
                )
            except Exception:
                receipt = None
            try:
                if receipt is None:
                    raise Refused(fail_code)
                title = _title_owned_coordinator_pane(
                    handoff['terminal']['handle'], handoff['title'], current=term_raw.get('title'),
                )
                if title is None:
                    raise Refused(fail_code)
                if agy_seat is not None:
                    _prove_isolated_agy_launch(executable, agy_seat, worktree, env=env)
                if agent == 'codex':
                    # Receipt publication and the title update can outlive a settings change.
                    from om_roles_thin import codex_folder_trust
                    argv += codex_folder_trust(coord_project, worktree)
                os.execve(executable, argv, env)
            except BaseException:
                if receipt is not None:
                    _remove_coordinator_launch(receipt[0], expected_payload=receipt[1])
                raise
            return None
        _exec_analyst_provider(executable, argv, env)
    except BaseException as exc:
        if agy_seat is not None:
            _cleanup_agy_seat_dir(agy_seat['gemini_dir'])
        if isinstance(exc, Refused):
            role = 'Analyst' if analyst else 'coordinator'
            detail = exc.detail
            if diagnostic is not None:
                error = _analyst_launch_error(exc, diagnostic['stage'])
                if error['class'] != 'Refused':
                    detail = f"{error['class']}: {error['message']}"
                _write_analyst_failure(worktree, diagnostic, error)
            _print_refusal(str(exc), role=role, agent=agent, detail=detail)
            return HELD
        if isinstance(exc, (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.TimeoutExpired)):
            role = 'Analyst' if analyst else 'coordinator'
            print(f'Could not launch {agent.capitalize()} in the {role} terminal.', file=sys.stderr)
            if diagnostic is not None:
                error = _analyst_launch_error(exc, diagnostic['stage'])
                print(f"{error['class']}: {error['message']}", file=sys.stderr)
                _write_analyst_failure(worktree, diagnostic, error)
            return HELD
        raise


def _parse_flag_values(args, *, value_flags, bool_flags=()):
    """Parse exact long flags without argparse (internal launcher CLI, same style as start())."""
    values = {}
    flags = set()
    index = 0
    while index < len(args):
        token = args[index]
        if token in bool_flags:
            if token in flags:
                return None, None
            flags.add(token)
            index += 1
        elif token in value_flags and index + 1 < len(args) and token not in values:
            values[token] = args[index + 1]
            index += 2
        else:
            return None, None
    return values, flags


def _prove_close_analyst_run(native, record):
    if _read_target_analyst_run(native, record['terminal']['handle']) != (
        record['run'], record['run_generation'],
    ):
        raise Refused('analyst_run_foreign')


def _close_challenger_dispatches(record):
    import om_core as c
    import om_pod_reads

    namespace = 'folder-' + record['analysts_project_id']
    try:
        ledger = om_pod_reads.read_objective_log(
            om_pod_reads.pod_objectives_home(home=c.HOME), namespace, record['objective'], owner_uid=c.uidgid()[0],
        )
    except om_pod_reads.Problem:
        raise Refused('analyst_close_helper_unproved') from None
    return [
        row for row in ledger['unsettled_assignments'] + ledger['accepted_dispatches']
        if row['role'] == 'investigate' and isinstance(row['dispatch'], str) and isinstance(row['task'], str)
    ]


def _close_worker_matches(native, binding, record, assignment):
    from om_orca_names import MetadataError

    dispatch = assignment['dispatch']
    try:
        shown = _local_call(native, 'orchestration', 'worker-show', '--dispatch', dispatch, '--full', timeout=10)
    except MetadataError as exc:
        if exc.code == 'dispatch_not_found':
            return False
        raise
    worker = shown.get('dispatch') or {}
    resource = shown.get('terminalResource') or {}
    terminal = shown.get('terminal')
    return ((shown.get('observation') or {}).get('exactWorker') is True
            and worker.get('id') == resource.get('ownerDispatchId') == dispatch
            and worker.get('taskId') == assignment['task'] and worker.get('runId') == record['run']
            and worker.get('assigneeHandle') == _worker_terminal_handle(shown) == binding['handle']
            and worker.get('assigneePaneKey') == binding['tabId'] + ':' + binding['leafId']
            and resource.get('worktreeId') == binding['worktreeId']
            and isinstance(terminal, dict) and analyst_terminal_binding(terminal) == binding)


def _close_designer_receipt(row, analyst, record):
    receipt, _ = read_folder_designer_seat(
        row, analyst, expected_repo=record['studied_repo'], expected_task=record['task_slug'],
        expected_run=record['run'], expected_run_generation=record['run_generation'],
    )
    return receipt


def _close_challenger_assignment_matches(prove_objective, assignment):
    proof = prove_objective(assignment=assignment['assignment'])['assignment']
    return (proof['profile'] == CHALLENGER_PROFILE and proof['void'] is False
            and proof['role'] == 'investigate'
            and proof['task'] == assignment['task'] and proof['dispatch'] == assignment['dispatch'])


def _extra_analyst_tab(row, code='analyst_close_helper_unproved'):
    handle = row.get('handle')
    if not isinstance(handle, str) or not HANDLE.fullmatch(handle):
        return Refused(code)
    return Refused(code, detail=f'Tab {handle} would be removed with the workspace. Save its work and close it first.')


def _prove_analyst_close_terminals(native, rows, record, prove_objective):
    """Prove the Analyst and each helper together before any terminal is closed."""
    if not rows:
        return []
    analyst = next((row for row in rows if row['handle'] == record['terminal']['handle']), None)
    if analyst is None:
        raise _extra_analyst_tab(rows[0], 'analyst_close_record_unproved')
    if analyst_terminal_binding(analyst) != record['terminal']:
        raise Refused('analyst_close_record_unproved')
    live_record, _ = read_folder_analyst_seat(analyst)
    if live_record != record:
        raise Refused('analyst_close_record_unproved')
    _prove_close_analyst_run(native, record)

    helpers = []
    assignments = None
    for row in rows:
        if row is analyst:
            continue
        binding = analyst_terminal_binding(row)
        designer = _close_designer_receipt(row, analyst, record)
        assignment = None
        if designer is not None:
            if designer['source'] == 'launched':
                if not _close_worker_matches(native, binding, record, designer):
                    raise _extra_analyst_tab(row)
                assignment = designer
        else:
            if folder_terminal_identity(row) is None:
                raise _extra_analyst_tab(row)
            if assignments is None:
                assignments = _close_challenger_dispatches(record)
            for candidate in assignments:
                if (_close_worker_matches(native, binding, record, candidate)
                        and _close_challenger_assignment_matches(prove_objective, candidate)):
                    assignment = candidate
                    break
            if assignment is None:
                raise _extra_analyst_tab(row)
        helpers.append((binding, designer, assignment))
    return [*helpers, (record['terminal'], None, None)]


_ANALYST_CLOSE_PENDING = 'analyst-close.pending'


def _keep_analyst_transcript(record, root):
    """Copy a closed seat's conversation beside its plan. The seat is gone by then: a failure is named, never held."""
    import shutil
    import tempfile
    import om_core as c
    from om_roles_thin import _retained_session_file

    folder = c.HOME / 'evidence' / record['studied_repo'] / 'analysts' / record['task_slug'] / 'transcripts'
    session, agent = _analyst_record_session(record), (record.get('route') or {}).get('agent')
    try:
        source = session and agent and _retained_session_file(session, {'worktree': root}, {'agent': agent})
        if not folder.parent.is_dir() or folder.is_symlink():
            return 'not copied: its evidence folder is missing or a link'
        if not source:      # a repeated close may come after the session file is gone
            earlier = [path for path in folder.glob(f'*{session}.jsonl') if path.is_file() and not path.is_symlink()]
            return str(earlier[0]) if session and earlier else 'not copied: its session file was not found'
        folder.mkdir(mode=0o700, exist_ok=True)
        kept = folder / source.name
        fd, partial = tempfile.mkstemp(dir=folder)      # always a new file, mode 0600
        try:
            with open(source, 'rb') as conversation, open(fd, 'wb') as copy:
                shutil.copyfileobj(conversation, copy)
            os.replace(partial, kept)
        except OSError:
            os.unlink(partial)
            raise
    except OSError as exc:
        return f'not copied: {exc}'
    return str(kept)


def close_analyst(selector, words, *, native=None, pod_runner=_run_pod):
    """Close the terminals in one verified Lab seat, forget its row, then drop its Pod objective."""
    from om_admin_store import canonical
    from om_orca_names import MetadataError, _rows
    from om_redact import credential_literals
    from om_roles_thin import (
        GONE_TERMINAL_CODES, RoleProblem, operator_closed_reason, prove_tab_unused, read_status_entry,
    )

    if not words.strip() or len(words.strip()) > 1000 or credential_literals(words):
        raise Refused('analyst_close_words_required')
    _verified_director_caller(native)
    root = str(_validate_analysts_root_dir())
    workspace_id = selector[3:] if selector.startswith('id:') else ''
    project, instance = _folder_workspace_id_parts(workspace_id, root)
    if project is None or project != verify_analysts_project(native)['repo_id']:
        raise Refused('analyst_workspace_invalid')

    def workspace_present():
        rows = _rows(_local_call(native, 'worktree', 'list', '--repo', 'id:' + project,
                                 '--limit', '1000', timeout=10), 'worktrees')
        return any(row['id'] == workspace_id for row in rows)

    with _analyst_workspace_lock(workspace_id, create=False) as directory:
        scan = scan_folder_analyst_records()
        records = [row for row in scan['records'] if row['workspace_id'] == workspace_id]
        if not records:     # An earlier close may have finished: the same answer again.
            records = [_read_folder_status_entry(directory, name)[0] for name in os.listdir(directory)
                       if name.endswith('.analyst' + _RETIRED)]
        if not scan['ok'] or len(records) != 1:
            raise Refused('analyst_close_record_unproved')
        record, = records
        objective = record['objective']
        if objective != analyst_objective_id(
            root, analyst_objective_binding(record, record['terminal']), record['run'],
            task=record['task_slug'], workspace_id=workspace_id,
        ):
            raise Refused('analyst_close_record_unproved')
        pending = {'schema': 'ce-analyst-close/v1', 'receipt_sha256': hashlib.sha256(canonical(record)).hexdigest()}

        def attest():
            _write_owner_analyst_record(
                _analyst_workspace_status_dir(workspace_id), _ANALYST_CLOSE_PENDING,
                canonical(pending), lock_dir_fd=directory,
            )

        def attested():
            try:
                return read_status_entry(directory, _ANALYST_CLOSE_PENDING) == pending
            except FileNotFoundError:
                return False

        def require_own_run():
            try:
                run = _local_call(native, 'orchestration', 'run-show', '--id', record['run'],
                                  '--full', timeout=10)['run']
            except MetadataError as exc:
                if exc.code == 'run_not_found':
                    return
                raise
            if (run.get('id') != record['run'] or 'coordinator_handle' not in run
                    or (run['coordinator_handle'] is not None and
                        (run['coordinator_handle'], run.get('consumer_generation')) !=
                        (record['terminal']['handle'], record['run_generation']))):
                raise Refused('analyst_run_foreign')

        def closed_already_reason():
            """None when the seat's tab was closed by hand and nothing of the Analyst still runs (#1370); else why."""
            old = record['terminal']
            handle = old['handle']
            gone = False
            pane = None
            try:
                pane = _local_call(native, 'terminal', 'show', '--terminal', handle, timeout=5)['terminal']
            except MetadataError as exc:
                if exc.code not in GONE_TERMINAL_CODES:
                    return f'Orca did not prove tab {handle} closed.'
                gone = True
            except KeyError:
                return f'Orca did not prove tab {handle} closed.'
            if not gone:
                reason = operator_closed_reason(
                    pane, handle, session=_analyst_record_session(record), worktree=root,
                    proc=PROC, **_closed_tab_facts(old),
                )
                if reason is not None:
                    return reason
            else:
                facts = _closed_tab_facts(old)
                tab, sep, leaf = (facts['pane_key'] or '').partition(':')
                if not sep or not tab or not leaf:
                    return f'The saved record is missing its recorded pane_key for closed tab {handle}.'
                try:
                    prove_tab_unused({'handle': handle, 'tabId': tab, 'leafId': leaf},
                                     _analyst_record_session(record), worktree=root, proc=PROC)
                except RoleProblem as problem:
                    return problem.message
            proc_state = _recorded_process_state(record)
            if proc_state != 'gone':
                pid = (record.get('process') or {}).get('pid')
                if proc_state == 'live':
                    return f'Recorded process {pid} is still running for closed tab {handle}.'
                return f'Recorded process {pid} could not be read, so {handle} is not proved unused.'
            if record.get('boot_id') == boot_id() and not _process_positively_dead(record['process'], proc=PROC):
                pid = (record.get('process') or {}).get('pid')
                return f'Recorded process {pid} could not be proved dead for closed tab {handle}.'
            return None

        def require_pending(detail=None):
            if not attested():
                raise Refused('analyst_close_unattested',
                              detail=detail or 'No verified close attempt matches this Analyst receipt.')
            require_own_run()

        def prove_objective(*, assignment=None):
            return _verify_persisted_folder_objective_binding(
                repository='folder-' + project, obj_id=objective, worktree=root, run_id=record['run'],
                workspace_selector=selector, workspace_instance_id=instance, include_ended=True,
                assignment=assignment,
            )

        def plan_marker(*, check_only):
            import om_core as c
            from om_work.analyst_plans import mark_plan_closed

            try:
                mark_plan_closed(c.HOME / 'evidence', record['studied_repo'], record['task_slug'],
                                 owner_uid=c.uidgid()[0], check_only=check_only)
            except (OSError, ValueError) as exc:
                raise Refused('analyst_close_plan_marker_failed', detail=str(exc)) from None

        state = prove_objective()['state']
        plan_marker(check_only=True)
        if workspace_present():
            _require_open_analyst_objective(objective, state)
            analyst_folder_placement(
                native, {'worktreeId': workspace_id, 'worktreePath': root},
                repo=record['studied_repo'], task=record['task_slug'], allow_legacy_display=True,
            )

            def terminals():
                return _rows(_local_call(native, 'terminal', 'list', '--worktree', selector,
                                         '--limit', '1000', timeout=10), 'terminals')

            def close_binding(row):
                try:
                    return analyst_terminal_binding(row)
                except Refused as exc:
                    if (row.get('executionHostId') == 'local' and row.get('worktreeId') == workspace_id
                            and row.get('worktreePath') == root and row.get('handle') != record['terminal']['handle']):
                        raise _extra_analyst_tab(row, exc.code) from None
                    raise

            rows = terminals()
            bindings = [close_binding(row) for row in rows]
            handles = {binding['handle'] for binding in bindings}
            if len(handles) != len(bindings) or any(
                not HANDLE.fullmatch(binding['handle']) or binding['worktreeId'] != workspace_id
                or binding['worktreePath'] != root for binding in bindings
            ):
                raise Refused('analyst_terminal_unknown')
            close_hold = None
            if not rows and not attested():
                close_hold = closed_already_reason()
                if close_hold is None:
                    require_own_run()
                    attest()
            # Close individual panes by handle so a split tab cannot close an unverified pane.
            for binding, designer, assignment in _prove_analyst_close_terminals(native, rows, record, prove_objective):
                handle = binding['handle']
                _prove_close_analyst_run(native, record)
                current = _local_call(native, 'terminal', 'show', '--terminal', handle, timeout=5)['terminal']
                if close_binding(current) != binding:
                    raise Refused('analyst_terminal_unknown')
                analyst = current
                if binding != record['terminal']:
                    analyst = _local_call(native, 'terminal', 'show', '--terminal', record['terminal']['handle'],
                                          timeout=5)['terminal']
                if read_folder_analyst_seat(analyst)[0] != record:
                    raise Refused('analyst_close_record_unproved')
                if designer is not None and _close_designer_receipt(current, analyst, record) != designer:
                    raise Refused('analyst_close_helper_unproved')
                if (designer is None and assignment is not None
                        and not _close_challenger_assignment_matches(prove_objective, assignment)):
                    raise Refused('analyst_close_helper_unproved')
                if assignment is not None and not _close_worker_matches(native, binding, record, assignment):
                    raise Refused('analyst_close_helper_unproved')
                if binding == record['terminal']:
                    remaining = [close_binding(row) for row in terminals()]
                    for other in remaining:
                        if other['handle'] != handle:
                            raise _extra_analyst_tab(other, 'analyst_close_terminals_remain')
                    if remaining != [binding]:
                        raise Refused('analyst_close_terminals_remain')
                    # Record the approved and verified attempt before closing the final handle.
                    # A retry can match this attempt even after the handle disappears.
                    attest()
                reply = _local_call(native, 'terminal', 'close', '--terminal', handle, timeout=10)
                if reply['close'].get('handle') != handle:
                    raise Refused('analyst_close_unconfirmed')
            require_pending(close_hold)
            if remaining := terminals():
                raise _extra_analyst_tab(remaining[0], 'analyst_close_terminals_remain')
            _local_call(native, 'worktree', 'rm', '--worktree', selector, timeout=30)
            if workspace_present():
                raise Refused('analyst_close_workspace_remains')
        # Pod admits this cross-workspace drop only after Orca no longer lists the seat.
        if state == 'open':
            require_pending()
            pod_runner(['drop', '--objective', objective, '--why', 'Finished Analyst seat',
                        '--words', words, '--json'], cwd=root)
            state = prove_objective()['state']
        if state != 'dropped':
            raise Refused('analyst_close_objective_remains')
        plan_marker(check_only=False)
        name = _analyst_receipt_name(record['terminal'])
        if name in os.listdir(directory):
            os.rename(name, name + _RETIRED, src_dir_fd=directory, dst_dir_fd=directory)
            os.fsync(directory)
    return {'ok': True, 'workspace': selector, 'objective': objective, 'state': state,
            'transcript': _keep_analyst_transcript(record, root)}


def backfill_closed_plans(*, apply=False, reason='retired plan backfill', native=None,
                          evidence_root=None, status_root=None, closed_date=None):
    """Plan or apply `Status: Closed (...)` markers on retired PLAN.md files with no live Analyst workspace."""
    import om_core as c
    from om_work.analyst_plans import live_analyst_plans, plan_backfill_closed

    analysts_info = verify_analysts_project(native)

    def read_live():
        return live_analyst_plans(
            lambda *words, **kw: _local_call(native, *words, timeout=kw.get('timeout', 10)),
            status_root=status_root,
            analysts_root=analysts_info['root'],
        )

    live_plans = read_live()
    if live_plans is None:
        raise Refused('analyst_live_inventory_unavailable',
                      detail='Live Analyst workspaces or records could not be verified.')
    root = pathlib.Path(evidence_root) if evidence_root is not None else (c.HOME / 'evidence')
    try:
        return plan_backfill_closed(
            root, owner_uid=c.uidgid()[0], live_plans=live_plans,
            closed_date=closed_date, reason=reason, apply=apply,
            live_recheck=read_live if apply else None,
        )
    except (OSError, ValueError) as exc:
        raise Refused('analyst_backfill_failed', detail=str(exc)) from None


def _backfill_closed_plans_cli(args):
    apply_flag = False
    rest = []
    for arg in args:
        if arg == 'apply' and not apply_flag and not rest:
            apply_flag = True
        else:
            rest.append(arg)
    values, flags = _parse_flag_values(rest, value_flags={'--reason'})
    if values is None or flags or not values.keys() <= {'--reason'}:
        print("Usage: om-coordinator-launch backfill-closed-plans [apply] [--reason 'retired plan backfill']",
              file=sys.stderr)
        return USAGE
    try:
        result = backfill_closed_plans(
            apply=apply_flag,
            reason=values.get('--reason', 'retired plan backfill'),
        )
    except Refused as exc:
        _print_refusal(str(exc), role='Analyst plan backfill', detail=exc.detail)
        return HELD
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        print('Analyst plan backfill could not be confirmed.', file=sys.stderr)
        return HELD
    print(json.dumps(result, sort_keys=True))
    return 0


def _close_analyst_cli(args):
    values, _ = _parse_flag_values(args, value_flags={'--workspace', '--words'})
    if values is None or values.keys() != {'--workspace', '--words'}:
        print("Usage: om-coordinator-launch close-analyst --workspace id:WORKSPACE --words 'j3w1 authorization'",
              file=sys.stderr)
        return USAGE
    try:
        result = close_analyst(values['--workspace'], values['--words'])
    except Refused as exc:
        _print_refusal(str(exc), role='Analyst close', detail=exc.detail)
        return HELD
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        print('Analyst close could not be confirmed. Inspect the exact workspace and Pod objective before retrying.',
              file=sys.stderr)
        return HELD
    print(json.dumps(result, sort_keys=True))
    return 0


def _designer_cli(args):
    values, _ = _parse_flag_values(
        args,
        value_flags={'--title', '--spec', '--spec-file', '--profile', '--route', '--reason', '--name', '--objective',
                     '--startup-shell'},
    )
    if (values is None or '--title' not in values
            or (('--spec' in values) == ('--spec-file' in values))
            or (('--route' in values) != ('--reason' in values))
            or ('--startup-shell' in values and not HANDLE.fullmatch(values['--startup-shell']))):
        print(f'Usage: {DESIGNER_CLI_USAGE}', file=sys.stderr)
        return USAGE
    try:
        result = dispatch_designer(
            pathlib.Path.cwd(), values['--title'],
            spec=values.get('--spec'), spec_file=values.get('--spec-file'),
            profile=values.get('--profile', DESIGNER_PROFILE),
            route=values.get('--route'), reason=values.get('--reason'),
            name=values.get('--name'), objective=values.get('--objective'), startup_shell=values.get('--startup-shell'),
        )
    except Refused as exc:
        _print_refusal(str(exc), role='Designer', detail=exc.detail)
        return HELD
    except (OSError, ValueError, subprocess.TimeoutExpired):
        print('Could not start Designer seat.', file=sys.stderr)
        return HELD
    print(json.dumps(result, sort_keys=True))
    return 0


def _plan_review_cli(args):
    values, flags = _parse_flag_values(
        args,
        value_flags={'--plan', '--title', '--brief', '--brief-file', '--author-agent', '--objective', '--repo', '--task'},
        bool_flags={'--dry-run'},
    )
    if (values is None or '--plan' not in values or '--title' not in values
            or ('--brief' in values and '--brief-file' in values)
            or (('--repo' in values) != ('--task' in values))):
        print('Usage: om-coordinator-launch plan-review --plan PATH --title TITLE '
              '[--brief TEXT | --brief-file PATH] [--author-agent AGENT] [--objective ID] '
              '[--repo REPO --task TASK] [--dry-run]',
              file=sys.stderr)
        return USAGE
    worktree = pathlib.Path.cwd()
    try:
        result = dispatch_plan_review(
            worktree, values['--plan'], values['--title'],
            brief=values.get('--brief', ''), brief_file=values.get('--brief-file'),
            author_agent=values.get('--author-agent'),
            objective=values.get('--objective'), dry_run='--dry-run' in flags,
            repo=values.get('--repo'), task=values.get('--task'),
        )
    except Refused as exc:
        _print_refusal(str(exc), role='Challenger', detail=exc.detail)
        return HELD
    except (OSError, ValueError, subprocess.TimeoutExpired):
        print('Could not start Challenger plan review.', file=sys.stderr)
        return HELD
    print(json.dumps(result, sort_keys=True))
    return 0 if result.get('ok') is True else HELD


def _bind_designer_cli(args):
    values, flags = _parse_flag_values(
        args,
        value_flags={'--analyst', '--designer'},
        bool_flags={'--legacy-analyst'},
    )
    if values is None or '--analyst' not in values or '--designer' not in values:
        print('Usage: om-coordinator-launch bind-designer --analyst TERM_ANALYST --designer TERM_DESIGNER [--legacy-analyst]',
              file=sys.stderr)
        return USAGE
    try:
        result = bind_designer(
            values['--analyst'], values['--designer'],
            legacy_analyst='--legacy-analyst' in flags,
        )
    except Refused as exc:
        _print_refusal(str(exc), role='Designer', detail=exc.detail)
        return HELD
    except (OSError, ValueError, subprocess.TimeoutExpired):
        print('Could not bind Designer seat.', file=sys.stderr)
        return HELD
    print(json.dumps(result, sort_keys=True))
    return 0


def _retitle_analyst_cli(args):
    values, _ = _parse_flag_values(args, value_flags={'--analyst', '--topic-title'})
    if (values is None or values.keys() != {'--analyst', '--topic-title'}
            or values['--topic-title'].startswith('--')
            or not valid_analyst_topic_title(values['--topic-title'])):
        print('Usage: om-coordinator-launch retitle --analyst EXACT_TERM --topic-title TITLE '
              '(1 to 120 printable characters, no surrounding whitespace or credentials).', file=sys.stderr)
        return USAGE
    try:
        result = retitle_analyst(values['--analyst'], values['--topic-title'])
    except Refused as exc:
        _print_refusal(str(exc), role='Analyst')
        if str(exc) == 'analyst_topic_refused':
            print('The resulting private Analyst receipt must fit in 2048 bytes and contain no credentials.',
                  file=sys.stderr)
        return HELD
    except (OSError, ValueError, RecursionError, subprocess.TimeoutExpired):
        print('Could not safely update the private Analyst receipt.', file=sys.stderr)
        return HELD
    print(json.dumps(result, sort_keys=True))
    return 0


def _resume_cli(args):
    values, flags = _parse_flag_values(
        args,
        value_flags={
            '--worktree', '--objective', '--refused-reason', '--refused-agent', '--wait-ms',
            '--route', '--owner-card', '--words',
        },
        bool_flags={'--no-prompt', '--whole-seat'},
    )
    if (values is None or '--worktree' not in values
            or ('--whole-seat' in flags and '--route' not in values)
            or (('--owner-card' in values or '--words' in values) and '--route' not in values)
            or ('--route' in values and ('--refused-reason' in values or '--refused-agent' in values))):
        print(f'Usage: {RESUME_CLI_USAGE}', file=sys.stderr)
        return USAGE
    wait_ms = COORDINATOR_RESUME_WAIT_MS
    if '--wait-ms' in values:
        if not values['--wait-ms'].isdigit():
            print('Usage: --wait-ms must be a non-negative integer.', file=sys.stderr)
            return USAGE
        wait_ms = int(values['--wait-ms'])
    if '--refused-agent' in values:
        import om_agents
        if not om_agents.is_agent(om_agents.normalize(values['--refused-agent'])):
            print('Usage: --refused-agent must be a supported agent.', file=sys.stderr)
            return USAGE
    try:
        result = resume_coordinator(
            values['--worktree'],
            objective=values.get('--objective'),
            refused_reason=values.get('--refused-reason'),
            refused_agent=values.get('--refused-agent'),
            route=values.get('--route'),
            owner_card=values.get('--owner-card'),
            words=values.get('--words'),
            wait_ms=wait_ms,
            send_prompt='--no-prompt' not in flags,
            enforce_lead_parent=True,
            whole_seat='--whole-seat' in flags,
        )
    except Refused as exc:
        _print_refusal(str(exc), role='coordinator', detail=exc.detail)
        return HELD
    except (OSError, ValueError, subprocess.TimeoutExpired):
        print('Could not resume coordinator.', file=sys.stderr)
        return HELD
    print(json.dumps(result, sort_keys=True))
    if result.get('warning'):
        print(f"warning: {result['warning']}", file=sys.stderr)
    if result.get('ok') is not True:
        _print_refusal(
            str(result.get('code') or 'coordinator_resume_unconfirmed'),
            role='coordinator',
            detail=result.get('detail'),
        )
        return HELD
    return 0


def _select_cli(args):
    values, flags = _parse_flag_values(
        args,
        value_flags={'--refused-agent', '--refused-reason'},
    )
    if values is None or (('--refused-reason' in values) and '--refused-agent' not in values):
        print('Usage: om-coordinator-launch select [--refused-agent AGENT [--refused-reason TEXT]]', file=sys.stderr)
        return USAGE
    import om_agents
    import om_quota_handoff as qh
    refused_agents = ()
    refusal_kind = None
    if '--refused-agent' in values:
        agent = om_agents.normalize(values['--refused-agent'])
        if not om_agents.is_agent(agent):
            print('Usage: --refused-agent must be a supported agent.', file=sys.stderr)
            return USAGE
        reason = values.get('--refused-reason')
        if reason is not None:
            refusal_kind = qh.classify_coordinator_refusal(reason)
            if refusal_kind is None:
                _print_refusal(
                    'coordinator_non_quota_failure', role='coordinator',
                    detail='Refusal reason does not indicate provider quota loss or a supported content refusal.',
                )
                return HELD
            inferred = (
                qh.content_refusal_provider(reason)
                if refusal_kind == 'content_refusal'
                else _infer_refusal_reason_provider(reason)
            )
            if inferred is not None and inferred != agent:
                _print_refusal(
                    'coordinator_refused_provider_mismatch', role='coordinator',
                    detail=f'Refused provider {agent} contradicts refusal reason for {inferred}.',
                )
                return HELD
        refused_agents = (agent,)
    try:
        result = select_coordinator_launch_route(
            refused_agents=refused_agents,
            refusal_kind=refusal_kind,
        )
    except Refused as exc:
        _print_refusal(str(exc), role='coordinator', detail=exc.detail)
        return HELD
    except (OSError, ValueError, subprocess.TimeoutExpired):
        print('Could not select coordinator route.', file=sys.stderr)
        return HELD
    print(json.dumps(result, sort_keys=True))
    return 0


def main(args):
    if args[:1] == ['start']:
        return start(args[1:])
    if args[:1] == ['resume']:
        return _resume_cli(args[1:])
    if args[:1] == ['select']:
        return _select_cli(args[1:])
    if args[:1] == ['designer']:
        return _designer_cli(args[1:])
    if args[:1] == ['bind-designer']:
        return _bind_designer_cli(args[1:])
    if args[:1] == ['retitle']:
        return _retitle_analyst_cli(args[1:])
    if args[:1] == ['close-analyst']:
        return _close_analyst_cli(args[1:])
    if args[:1] == ['backfill-closed-plans']:
        return _backfill_closed_plans_cli(args[1:])
    if args[:1] == ['plan-review']:
        return _plan_review_cli(args[1:])
    return USAGE


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
