"""Ready GitHub issue start list and lead-only guarded start (`omctl tasks start-ready`, PES #878 / #896).

`--dry-run` is strictly read-only: lists open GitHub issues in `j3w1/os` labeled exactly
`ready`, excluding issues labeled `wait:*` or `on-hold:*` and issues with an open Pod objective, live
coordinator, or registered task worktree in the repository. It reports the working/waiting/resumable counts. Nothing is
written to Git, GitHub, Orca, Pod, Workboard, Watch, or OS state.

`--issue N` is lead-only guarded execution: verifies the caller is the live `os` lead,
serializes execution under an exclusive lock, rechecks readiness/hold/Pod objective binding, enforces
no duplicate start (including reservations and unknown effects before Pod opens), requires at least 2 free Pod build slots from proven active worker census
and caps, no Pod `implement` role hold, an eligible step of the permanent coordinator fallback chain
(`Neon` -> `Sol` -> `Opus` at the issue tier's effort), and available memory above the reviewed floor.
Refuses every pre-existing `issue-N` worktree path (regular path, symlink including dangling, dirty,
or apparently safe) without attempting Git or Orca adoption, creates a fresh task worktree via
`omctl tasks add`, and launches the selected coordinator with `Deliver #N` bound to
`pod open --issue N --target main`.
"""
from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import hashlib
import json
import math
import os
import pathlib
import re
import secrets
import stat
import subprocess
import sys
import time
from typing import Any, Callable
from urllib.parse import urlsplit

import ce_core as c
import ce_delivery_admission as admission
from ce_delivery_policy import read_policy
import ce_pod_reads as pod_reads
import ce_priority as priority

DEFAULT_PROJECT = 'os'
DEFAULT_BASE_BRANCH = 'main'


def default_start_ready_state_dir() -> pathlib.Path:
    """Single canonical path resolver for start-ready reservations, journal, and weekly counters."""
    import ce_roles_thin as roles_thin

    canonical_claude_dir = pathlib.Path('/home') / c.OWNER / '.cache/ce-dev/claude-status'
    if roles_thin.CLAUDE_STATUS_DIR != canonical_claude_dir:
        return pathlib.Path(roles_thin.CLAUDE_STATUS_DIR) / '.start-ready'
    return pathlib.Path(c.HOME) / '.cache/ce-dev/claude-status' / '.start-ready'
DEFAULT_TARGET = 'main'
READY_LABEL = 'ready'
HOLD_LABEL = 'on-hold:j3w1'
WAIT_LABELS = priority.WAIT_LABELS
WAIT_LABEL_PREFIX = priority.WAIT_LABEL_PREFIX
HOLD_LABEL_PREFIX = priority.HOLD_LABEL_PREFIX
hold_or_wait_labels = priority.hold_or_wait_labels

GH_ISSUE_LIMIT = 1000
MAX_GH_BYTES = 16 * 1024 * 1024
MAX_POD_LOG_LINE_BYTES = 2 * 1024 * 1024
MAX_TITLE_CHARS = 200

_POLICY = read_policy()
MIN_FREE_BUILD_SLOTS = _POLICY['min_free_build_slots']
WAITING_OR_PARKED_WAIT_TYPES = frozenset({'owner', 'designer', 'issue', 'release', 'parked'})

RECORD_SCHEMA = 'ce-start-ready-record/v1'
RECORD_STATES = frozenset({'sequenced', 'reserved', 'launched', 'unknown', 'failed_no_effect'})
WORKER_PAGE_SIZE = 100
WORKER_PAGE_BUDGET = 20
ORCA_CALLER_ENV_KEYS = frozenset({
    'ORCA_TERMINAL_HANDLE',
    'ORCA_AGENT_SESSION_ID',
    'ORCA_WORKTREE_ID',
    'ORCA_WORKSPACE_ID',
    'ORCA_PANE_KEY',
    'ORCA_TAB_ID',
    'ORCA_AGENT_LAUNCH_TOKEN',
})
MAX_STATE_FILES = 2048
MAX_STATE_FILE_BYTES = 64 * 1024
_CALLING_SEAT = object()

ISSUE_OBJECTIVE_RE = re.compile(r'issue-([1-9][0-9]{0,6})\Z')
ISSUE_DISPLAY_RE = re.compile(r'^#([1-9][0-9]{0,6})(?=\s|$)|\s#([1-9][0-9]{0,6})$')
ISSUE_RUN_RE = re.compile(r'Deliver #([1-9][0-9]{0,6})$|issue-([1-9][0-9]{0,6})(?=[:\s-]|$)')
GITHUB_LINK_RE = re.compile(
    r'https://github\.com/([A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100})/(issues|pull)/([1-9][0-9]{0,6})/?\Z',
    re.IGNORECASE,
)
ISSUE_RECORD_FILE_RE = re.compile(r'issue-([1-9][0-9]{0,6})\.json\Z')
ISSUE_ARG_RE = re.compile(r'[1-9][0-9]{0,6}\Z')
ISSUE_URL_RE = re.compile(
    r'https://github\.com/([A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100})/issues/([1-9][0-9]{0,6})\Z'
)
ISSUE_DIGEST_RE = re.compile(r'[0-9a-f]{64}\Z')
HEX40_RE = re.compile(r'[0-9a-f]{40}\Z')
MERGE_READY_HEAD_RE = re.compile(r'(?im)(?:^|[\s\-\(\[,*])head\s*[:=]\s*`?([0-9a-f]{7,40})`?\b')
TEXT_SOURCE_KEYS = frozenset({'kind', 'text'})
ISSUE_SOURCE_KEYS = frozenset({'kind', 'repository', 'number', 'title', 'digest'})
HISTORIC_ISSUE_SOURCE_KEYS = frozenset({'kind', 'repository', 'number', 'title'})


class StartReadyRefused(Exception):
    """Fail-closed refusal when preconditions fail or GitHub/Pod/Orca/host reads are unavailable or incomplete."""

    def __init__(self, code: str, message: str, detail: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail or {}


@dataclasses.dataclass
class StartReadyEnv:
    """Injectable runtime boundary for gh, pod, orca, Pod state path, lock/state dir, lead proof, and launcher."""

    project: str = DEFAULT_PROJECT
    repo_slug: str = f'{c.OWNER}/{DEFAULT_PROJECT}'
    pod_objectives_dir: pathlib.Path | None = None
    state_dir: pathlib.Path | None = None
    worktrees_root: pathlib.Path | None = None
    run_cmd: Callable[..., tuple[int, str, str]] | None = None
    owner_uid: int | None = None
    euid: int | None = None
    now: Callable[[], float] | float | None = None
    boot_id_reader: Callable[[], str] | None = None
    load_reader: Callable[[], tuple[float, int] | None] | None = None
    memory_reader: Callable[[], tuple[int, int | None]] | None = None
    pressure_reader: Callable[[], dict[str, Any]] | None = None
    monotonic: Callable[[], float] | None = None
    calibration_path: pathlib.Path | None = None
    host: str | None = None
    verify_lead: Callable[[str], str] | None = None
    launch_coordinator: Callable[..., dict[str, Any]] | None = None
    quota_reader: Callable[[], dict[str, Any] | None] | None = None
    claude_reader: Callable[[], dict[str, Any] | None] | None = None
    receipt_checker: Callable[[dict[str, Any], dict[str, dict[str, Any]]], bool] | None = None
    orca_db: pathlib.Path | None = None
    git_head_info: Callable[[str], tuple[str, float] | None] | None = None
    installed_issues_reader: Callable[[], set[int] | None] | None = None
    watch_reservation: bool = False

    def resolved_pod_objectives_dir(self) -> pathlib.Path:
        if self.pod_objectives_dir is not None:
            return self.pod_objectives_dir
        try:
            return pod_reads.pod_objectives_home()
        except pod_reads.Problem as exc:
            raise StartReadyRefused(
                'pod_state_home_invalid',
                f'Pod objectives path is invalid: {exc}',
                {'code': exc.code},
            ) from None

    def resolved_state_dir(self) -> pathlib.Path:
        if self.state_dir is not None:
            return pathlib.Path(self.state_dir)
        return default_start_ready_state_dir()

    def resolved_worktrees_root(self) -> pathlib.Path:
        if self.worktrees_root is not None:
            return pathlib.Path(self.worktrees_root)
        return c.HOME / 'worktrees'

    def resolved_orca_db(self) -> pathlib.Path:
        if self.orca_db is not None:
            return pathlib.Path(self.orca_db)
        return c.HOME / '.config' / 'orca' / 'orchestration.db'

    def resolved_calibration_path(self) -> pathlib.Path:
        if self.calibration_path is not None:
            return pathlib.Path(self.calibration_path)
        if self.state_dir is not None:
            return pathlib.Path(self.state_dir) / admission.CALIBRATION
        return c.STATE / 'release-queue-gates' / admission.CALIBRATION


    def current_host(self) -> str:
        return os.uname().nodename if self.host is None else str(self.host)

    def current_time(self) -> float:
        if callable(self.now):
            return float(self.now())
        if self.now is not None:
            return float(self.now)
        return time.time()

    def current_boot_id(self) -> str:
        if callable(self.boot_id_reader):
            return str(self.boot_id_reader())
        import ce_coordinator_launch as launch

        return launch.boot_id()

    def effective_uid(self) -> int:
        return os.geteuid() if self.euid is None else self.euid

    def expected_owner_uid(self) -> int:
        return os.getuid() if self.owner_uid is None else self.owner_uid

    def exec(self, args: list[str], *, timeout: int = 30, all_runs: bool = False) -> tuple[int, str, str]:
        if self.run_cmd is not None:
            return self.run_cmd(args, timeout=timeout)
        if self.watch_reservation:
            from ce_admin_fam_pod import ORCA
            from ce_hermes_broker import pod_command

            if args in (['pod', 'status', '--all', '--json'], ['pod', 'config', '--json']):
                args = pod_command(*args[1:])
            elif args[:3] in (['orca', 'terminal', 'list'], ['orca', 'terminal', 'show'],
                              ['orca', 'terminal', 'wait'], ['orca', 'worktree', 'ps'],
                              ['orca', 'orchestration', 'worker-list'], ['orca', 'orchestration', 'run-show'],
                              ['orca', 'orchestration', 'run-list'],
                              ['orca', 'agent', 'list'], ['orca', 'agent', 'show']):
                args = [ORCA, *args[1:]]
            elif args[:3] not in (['gh', 'issue', 'list'], ['gh', 'issue', 'view']) and not (
                    len(args) >= 4 and args[0] == 'git' and args[1] == '-C' and args[3] == 'show'):
                return 126, '', 'unexpected_watch_reservation_command'
        run_kwargs: dict[str, Any] = {
            'stdin': subprocess.DEVNULL,
            'stdout': subprocess.PIPE,
            'stderr': subprocess.PIPE,
            'text': True,
            'timeout': timeout,
            'check': False,
        }
        if all_runs:
            # Orca worker-list defaults to all-Runs only from outside a bound seat's terminal and workspace.
            run_kwargs['cwd'] = '/'
            run_kwargs['start_new_session'] = True
            run_kwargs['env'] = {
                key: value
                for key, value in os.environ.items()
                if key not in ORCA_CALLER_ENV_KEYS
            }
        try:
            proc = subprocess.run(args, **run_kwargs)
            return proc.returncode, proc.stdout, proc.stderr
        except (OSError, subprocess.TimeoutExpired) as exc:
            return 127, '', f'{type(exc).__name__}: {exc}'


def _parse_json_strict(raw: str | bytes) -> Any:
    return pod_reads.loads(raw, parse_int=pod_reads._bounded_int)


def _clean_title(raw: str) -> str:
    cleaned = ''.join(' ' if (ord(ch) < 32 or ord(ch) == 127) else ch for ch in raw)
    collapsed = ' '.join(cleaned.split())
    if len(collapsed) > MAX_TITLE_CHARS:
        return collapsed[: MAX_TITLE_CHARS - 1].rstrip() + '…'
    return collapsed


def _issue_url_matches(url: Any, repo: str, number: int) -> bool:
    match = ISSUE_URL_RE.fullmatch(url) if isinstance(url, str) else None
    return bool(match and match.group(1).lower() == repo.lower() and int(match.group(2)) == number)


def _is_permanent_coordinator_route(route: Any, *, recorded_tier=None) -> bool:
    """Match a current route, or a retired route of the proved reserved tier."""
    from ce_roles_thin import coordinator_route_tier

    return (coordinator_route_tier(route) is not None
            or (recorded_tier is not None and coordinator_route_tier(route, recorded=True) == recorded_tier))


def _default_codex_route() -> dict[str, str]:
    """Return the configured default Codex coordinator route from OS's permanent route table."""
    from ce_roles_thin import COORDINATOR_DEFAULT_ROUTES

    if not COORDINATOR_DEFAULT_ROUTES:
        raise StartReadyRefused('codex_route_unconfigured', 'No default coordinator route is configured.')
    route = next(
        (
            dict(step)
            for step in COORDINATOR_DEFAULT_ROUTES
            if (
                step.get('agent') == 'codex'
                and isinstance(step.get('model'), str) and step['model']
                and isinstance(step.get('effort'), str) and step['effort']
            )
        ),
        None,
    )
    if route is None:
        raise StartReadyRefused(
            'codex_route_unconfigured',
            'Configured default coordinator route is not a valid Codex route.',
        )
    return route


def _read_first_objective_entry(
    objectives_dir: pathlib.Path,
    repo_key: str,
    objective: str,
    *,
    owner_uid: int,
) -> dict[str, Any]:
    """Read the first committed JSONL entry of one Pod objective log without following symlinks."""
    target = objectives_dir / repo_key / f'{objective}.jsonl'
    if not target.is_absolute() or any(part in ('', '.', '..') for part in target.parts[1:]):
        raise StartReadyRefused(
            'pod_log_unreadable',
            f'Pod objective log path for {objective} is not a canonical absolute path.',
        )
    try:
        dir_fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError as exc:
        raise StartReadyRefused('pod_log_unreadable', f'Cannot open filesystem root: {exc}') from None
    try:
        for part in target.parts[1:-1]:
            next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = next_fd
        file_fd = os.open(
            target.parts[-1],
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            dir_fd=dir_fd,
        )
    except FileNotFoundError:
        raise StartReadyRefused(
            'pod_log_unreadable',
            f'Pod objective log for open objective {objective} is missing.',
            {'objective': objective},
        ) from None
    except OSError as exc:
        raise StartReadyRefused(
            'pod_log_unreadable',
            f'Pod objective log for {objective} could not be opened safely without symlinks: {exc}',
            {'objective': objective},
        ) from None
    finally:
        os.close(dir_fd)

    try:
        with os.fdopen(file_fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != owner_uid or info.st_size <= 0:
                raise StartReadyRefused(
                    'pod_log_unreadable',
                    f'Pod objective log for {objective} is not a non-empty owner-owned regular file.',
                    {'objective': objective},
                )
            raw_line = stream.readline(MAX_POD_LOG_LINE_BYTES + 1)
    except StartReadyRefused:
        raise
    except OSError as exc:
        raise StartReadyRefused(
            'pod_log_unreadable',
            f'Pod objective log for {objective} could not be read: {exc}',
            {'objective': objective},
        ) from None

    if not raw_line or len(raw_line) > MAX_POD_LOG_LINE_BYTES or not raw_line.endswith(b'\n'):
        raise StartReadyRefused(
            'pod_log_unreadable',
            f'Pod objective log for {objective} has no bounded committed first entry.',
            {'objective': objective},
        )
    try:
        entry = _parse_json_strict(raw_line)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise StartReadyRefused(
            'pod_log_unreadable',
            f'Pod objective log for {objective} contains malformed JSON.',
            {'objective': objective},
        ) from None
    if not isinstance(entry, dict) or entry.get('kind') != 'objective' or entry.get('id') != objective:
        raise StartReadyRefused(
            'pod_log_unreadable',
            f'Pod objective log for {objective} does not begin with a matching objective entry.',
            {'objective': objective},
        )
    return entry


def _objective_issue_number(
    row: pod_reads.Row,
    repo_slug: str,
    *,
    objectives_dir: pathlib.Path,
    owner_uid: int,
) -> int | None:
    """Resolve the repository-scoped GitHub issue number bound to one open Pod objective, if any."""
    repo_key = pod_reads.key(repo_slug)
    entry = _read_first_objective_entry(objectives_dir, repo_key, row.objective, owner_uid=owner_uid)

    entry_repo = entry.get('repository')
    if not isinstance(entry_repo, str) or (
        entry_repo.lower() != repo_slug.lower() and entry_repo != repo_key
    ):
        raise StartReadyRefused(
            'pod_binding_mismatch',
            f'Pod objective log for {row.objective} does not match repository {repo_slug}.',
            {'objective': row.objective},
        )

    source = entry.get('source')
    if not isinstance(source, dict):
        raise StartReadyRefused(
            'pod_log_unreadable',
            f'Pod objective log for {row.objective} is missing a valid source object.',
            {'objective': row.objective},
        )

    source_keys = frozenset(source.keys())
    source_kind = source.get('kind')
    source_issue: int | None = None
    if source_kind == 'issue':
        if source_keys not in (ISSUE_SOURCE_KEYS, HISTORIC_ISSUE_SOURCE_KEYS):
            raise StartReadyRefused(
                'pod_log_unreadable',
                f'Pod objective log for {row.objective} has an invalid issue source shape.',
                {'objective': row.objective},
            )
        src_repo = source.get('repository')
        src_num = source.get('number')
        src_title = source.get('title')
        src_digest = source.get('digest') if 'digest' in source else None
        if (
            not isinstance(src_repo, str)
            or not pod_reads.SLUG.fullmatch(src_repo)
            or type(src_num) is not int
            or not (1 <= src_num <= 9_999_999)
            or not isinstance(src_title, str)
            or not src_title.strip()
            or ('digest' in source and (not isinstance(src_digest, str) or not ISSUE_DIGEST_RE.fullmatch(src_digest)))
        ):
            raise StartReadyRefused(
                'pod_log_unreadable',
                f'Pod objective log for {row.objective} has an invalid issue source binding.',
                {'objective': row.objective},
            )
        if src_repo.lower() == repo_slug.lower():
            source_issue = src_num
    elif source_kind == 'text':
        src_text = source.get('text')
        if source_keys != TEXT_SOURCE_KEYS or not isinstance(src_text, str) or not src_text.strip():
            raise StartReadyRefused(
                'pod_log_unreadable',
                f'Pod objective log for {row.objective} has an invalid text source.',
                {'objective': row.objective},
            )
    else:
        raise StartReadyRefused(
            'pod_log_unreadable',
            f'Pod objective log for {row.objective} has an unrecognized source kind.',
            {'objective': row.objective},
        )

    name_match = ISSUE_OBJECTIVE_RE.fullmatch(row.objective)
    if name_match is not None:
        named_num = int(name_match.group(1))
        if source_issue != named_num:
            raise StartReadyRefused(
                'pod_binding_mismatch',
                f'Pod objective {row.objective} does not bind issue #{named_num} in {repo_slug}.',
                {'objective': row.objective, 'issue': named_num},
            )
        return named_num

    return source_issue


def _list_open_pod_objectives_and_issues(env: StartReadyEnv, *, pod_reply=None) -> tuple[list[pod_reads.Row], dict[int, list[str]]]:
    """Read all open Pod rows and map repository issue numbers to sorted open Pod objective IDs."""
    rc, out, err = env.exec(['pod', 'status', '--all', '--json'], timeout=30) if pod_reply is None else pod_reply
    try:
        rows = pod_reads.objectives(rc, out)
    except pod_reads.Problem as exc:
        detail: dict[str, Any] = {'code': exc.code}
        if err:
            detail['stderr'] = err.strip()[:300]
        raise StartReadyRefused(
            'pod_unavailable',
            f'Pod status --all could not be read: {exc}',
            detail,
        ) from None

    repo_key = pod_reads.key(env.repo_slug)
    for row in rows:
        if row.problem is not None and (
            row.repository == repo_key
            or (pod_reads.SLUG.fullmatch(row.repository) and pod_reads.key(row.repository) == repo_key)
        ):
            raise StartReadyRefused(
                'pod_incomplete',
                f'Pod cannot read open objective log {row.objective} in {env.repo_slug} ({row.problem}).',
                {'code': 'pod_log_unreadable', 'objective': row.objective, 'problem': row.problem},
            )

    try:
        listed_rows = pod_reads.listed(rows, env.repo_slug)
    except pod_reads.Problem as exc:
        raise StartReadyRefused(
            'pod_incomplete',
            f'Pod status for {env.repo_slug} is incomplete: {exc}',
            {'code': exc.code},
        ) from None

    seen_ids = {row.objective for row in listed_rows}
    repo_rows = list(listed_rows)
    for row in rows:
        if (
            row.problem is None
            and row.objective not in seen_ids
            and pod_reads.key(row.repository) == repo_key
        ):
            seen_ids.add(row.objective)
            repo_rows.append(row)

    if not repo_rows:
        return rows, {}

    objectives_dir = env.resolved_pod_objectives_dir()
    owner_uid = env.expected_owner_uid()
    by_issue: dict[int, list[str]] = {}
    for row in repo_rows:
        issue_num = _objective_issue_number(
            row, env.repo_slug, objectives_dir=objectives_dir, owner_uid=owner_uid,
        )
        if issue_num is not None:
            by_issue.setdefault(issue_num, []).append(row.objective)

    return rows, {num: sorted(oids) for num, oids in by_issue.items()}


def _list_open_github_issues(env: StartReadyEnv, *, issue_cache=None) -> list[dict[str, Any]]:
    """Read open GitHub issues for `env.repo_slug` via read-only `gh issue list`."""
    rc, out, err = env.exec(
        [
            'gh', 'issue', 'list',
            '--repo', env.repo_slug,
            '--state', 'open',
            '--limit', str(GH_ISSUE_LIMIT),
            '--json', priority.ISSUE_FIELDS,
        ],
        timeout=30,
    )
    if rc != 0:
        detail = {'rc': rc}
        if err:
            detail['stderr'] = err.strip()[:300]
        raise StartReadyRefused(
            'github_unavailable',
            f'GitHub issue list for {env.repo_slug} failed (exit {rc}).',
            detail,
        )
    if not isinstance(out, str) or len(out.encode('utf-8')) > MAX_GH_BYTES:
        raise StartReadyRefused(
            'github_unreadable',
            f'GitHub issue list for {env.repo_slug} is missing or exceeds read bound.',
        )
    try:
        raw_issues = _parse_json_strict(out)
    except (ValueError, RecursionError):
        raise StartReadyRefused(
            'github_unreadable',
            f'GitHub issue list for {env.repo_slug} is not valid strict JSON.',
        ) from None
    if not isinstance(raw_issues, list):
        raise StartReadyRefused(
            'github_unreadable',
            f'GitHub issue list for {env.repo_slug} is not a JSON array.',
        )
    if len(raw_issues) >= GH_ISSUE_LIMIT:
        raise StartReadyRefused(
            'github_incomplete',
            f'GitHub returned {len(raw_issues)} open issues (reached limit {GH_ISSUE_LIMIT}); list may be truncated.',
            {'limit': GH_ISSUE_LIMIT},
        )

    issues: list[dict[str, Any]] = []
    seen_numbers: set[int] = set()
    for item in raw_issues:
        if not isinstance(item, dict):
            raise StartReadyRefused('github_malformed', 'GitHub returned a non-object issue entry.')
        number = item.get('number')
        title = item.get('title')
        url = item.get('url')
        state = item.get('state')
        labels = item.get('labels')
        if type(number) is not int or not (1 <= number <= 9_999_999):
            raise StartReadyRefused('github_malformed', 'GitHub returned an issue with an invalid number.')
        if number in seen_numbers:
            raise StartReadyRefused(
                'github_malformed',
                f'GitHub returned duplicate issue #{number} in {env.repo_slug}.',
            )
        seen_numbers.add(number)
        if not isinstance(title, str):
            raise StartReadyRefused('github_malformed', f'GitHub issue #{number} has a non-string title.')
        if not isinstance(state, str) or state.upper() not in ('OPEN', 'CLOSED'):
            raise StartReadyRefused('github_malformed', f'GitHub issue #{number} has an invalid state.')
        if not isinstance(url, str):
            raise StartReadyRefused('github_malformed', f'GitHub issue #{number} is missing a valid URL.')
        if not _issue_url_matches(url, env.repo_slug, number):
            raise StartReadyRefused(
                'github_repo_mismatch',
                f'GitHub issue #{number} URL does not match repository {env.repo_slug}.',
                {'number': number, 'url': url[:200]},
            )
        if not isinstance(labels, list):
            raise StartReadyRefused('github_malformed', f'GitHub issue #{number} has a non-list labels field.')
        label_names: list[str] = []
        for lbl in labels:
            if not isinstance(lbl, dict) or not isinstance(lbl.get('name'), str):
                raise StartReadyRefused('github_malformed', f'GitHub issue #{number} has a malformed label entry.')
            label_names.append(lbl['name'])
        if state.upper() != 'OPEN':
            continue
        if issue_cache is not None:
            issue_cache[number] = item
        issues.append({
            'number': number,
            'title': _clean_title(title),
            'url': url,
            'labels': tuple(label_names),
            'parent': item.get('parent'),
            'body': item.get('body'),
            'created_at': priority.epoch(item.get('createdAt')),
            'blockedBy': item.get('blockedBy'),
        })

    by_number = {row['number']: row for row in issues}
    from functools import cache
    from ce_work_overlap import install_blocker, shipped_issues

    @cache
    def installed():
        reader = env.installed_issues_reader
        return reader() if reader else shipped_issues(c.HOME / 'dev' / env.project, env.repo_slug)

    def parent(number):
        if number not in by_number:
            by_number[number] = priority.read_issue(env.repo_slug, number, run=env.exec)
        return by_number[number]

    for row in issues:
        row['blocker'] = install_blocker(row, installed)
        if READY_LABEL in row['labels']:
            row['priority'] = priority.resolve(row, env.repo_slug, parent)
    issues.sort(key=priority.key)
    return issues


def _parse_orca_envelope(rc: int, out: str, err: str, *, code: str, label: str) -> dict[str, Any]:
    if rc != 0:
        detail: dict[str, Any] = {'rc': rc}
        if err:
            detail['stderr'] = err.strip()[:300]
        raise StartReadyRefused(code, f'{label} failed (exit {rc}).', detail)
    if not isinstance(out, str) or len(out.encode('utf-8')) > MAX_GH_BYTES:
        raise StartReadyRefused(code, f'{label} output is missing or exceeds read bound.')
    try:
        payload = _parse_json_strict(out)
    except (ValueError, RecursionError):
        raise StartReadyRefused(code, f'{label} returned malformed JSON.') from None
    if not isinstance(payload, dict):
        raise StartReadyRefused(code, f'{label} returned a non-object JSON payload.')
    if 'ok' in payload:
        if payload.get('ok') is not True or not isinstance(payload.get('result'), dict):
            raise StartReadyRefused(code, f'{label} did not succeed.')
        return payload['result']
    return payload


def _verify_dev_os_lead(env: StartReadyEnv) -> str:
    """Verify the caller is the live standing lead of `env.project` and return its Orca Run ID."""
    if callable(env.verify_lead):
        run_id = env.verify_lead(env.project)
        if not isinstance(run_id, str) or not pod_reads.RUN.fullmatch(run_id):
            raise StartReadyRefused('lead_run_unknown', f'Lead Run ID for {env.project} could not be verified.')
        return run_id

    import ce_worktree as wt

    try:
        if wt.caller_context() != 'orca agent':
            raise StartReadyRefused(
                'lead_authority_required',
                f'Only the verified live {env.project} lead may use this start-ready operation.',
            )
        role, seat_worktree = wt.verified_seat()
        expected_lead = wt.project_lead(env.project)
    except StartReadyRefused:
        raise
    except Exception:
        raise StartReadyRefused(
            'lead_authority_required',
            f'Only the verified live {env.project} lead may use this start-ready operation.',
        ) from None
    if role != 'lead' or seat_worktree != expected_lead:
        raise StartReadyRefused(
            'lead_authority_required',
            f'Only the verified live {env.project} lead may use this start-ready operation.',
        )

    rc, out, err = env.exec(['orca', 'orchestration', 'run-current', '--environment', 'local', '--full', '--json'], timeout=15)
    result = _parse_orca_envelope(rc, out, err, code='lead_run_unknown', label='orca orchestration run-current')
    run_obj = result.get('run')
    run_id = run_obj.get('id') if isinstance(run_obj, dict) else None
    if not isinstance(run_id, str) or not pod_reads.RUN.fullmatch(run_id):
        raise StartReadyRefused(
            'lead_run_unknown',
            f'Could not verify the active Orca Run for the {env.project} lead.',
        )
    return run_id


def _open_state_dir(state_dir: pathlib.Path, *, owner_uid: int, create=True) -> int | None:
    """Safely create/open the private 0700 state directory without following symlinks."""
    state_dir = pathlib.Path(state_dir)
    if not state_dir.is_absolute() or any(part in ('', '.', '..') for part in state_dir.parts[1:]):
        raise StartReadyRefused('start_ready_state_unreadable', 'start-ready state directory path is invalid.')
    try:
        dir_fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError as exc:
        raise StartReadyRefused('start_ready_state_unreadable', f'Cannot open filesystem root: {exc}') from None
    try:
        parts = state_dir.parts[1:]
        for idx, part in enumerate(parts):
            is_leaf = (idx == len(parts) - 1)
            try:
                next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
            except FileNotFoundError:
                if not create:
                    os.close(dir_fd)
                    return None
                os.mkdir(part, 0o700 if is_leaf else 0o755, dir_fd=dir_fd)
                next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = next_fd
        info = os.fstat(dir_fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != owner_uid or (info.st_mode & 0o077):
            os.close(dir_fd)
            raise StartReadyRefused(
                'start_ready_state_unreadable',
                'start-ready state directory must be an owner-owned 0700 directory.',
            )
        return dir_fd
    except StartReadyRefused:
        raise
    except OSError as exc:
        with contextlib.suppress(OSError):
            os.close(dir_fd)
        raise StartReadyRefused(
            'start_ready_state_unreadable',
            f'Could not safely open start-ready state directory: {exc}',
        ) from None


@contextlib.contextmanager
def _start_ready_lock(env: StartReadyEnv):
    """Non-blocking exclusive lock serializing all `start-ready --issue` executions."""
    owner_uid = env.expected_owner_uid()
    dir_fd = _open_state_dir(env.resolved_state_dir(), owner_uid=owner_uid)
    lock_fd = None
    try:
        try:
            lock_fd = os.open(
                'start-ready.lock',
                os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=dir_fd,
            )
        except OSError as exc:
            raise StartReadyRefused(
                'start_ready_state_unreadable',
                f'Could not open start-ready lock file: {exc}',
            ) from None
        info = os.fstat(lock_fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != owner_uid or (info.st_mode & 0o077):
            raise StartReadyRefused('start_ready_state_unreadable', 'start-ready lock file has unsafe ownership or mode.')
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise StartReadyRefused(
                'start_ready_busy',
                'Another omctl tasks start-ready invocation is already running.',
            ) from None
        yield dir_fd
    finally:
        if lock_fd is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(lock_fd)
        with contextlib.suppress(OSError):
            os.close(dir_fd)


def _read_state_records(dir_fd: int, *, env: StartReadyEnv) -> list[dict[str, Any]]:
    """Read and validate all `issue-*.json` reservation/launch records from `dir_fd`."""
    owner_uid = env.expected_owner_uid()
    try:
        names = sorted(os.listdir(dir_fd))
    except OSError as exc:
        raise StartReadyRefused(
            'start_ready_state_unreadable',
            f'Could not list start-ready state directory: {exc}',
        ) from None
    if len(names) > MAX_STATE_FILES:
        raise StartReadyRefused('start_ready_state_unreadable', 'start-ready state directory exceeds file bound.')

    records: list[dict[str, Any]] = []
    for name in names:
        if name == 'start-ready.lock' or name.startswith('.tmp-'):
            continue
        match = ISSUE_RECORD_FILE_RE.fullmatch(name)
        if match is None:
            continue
        expected_issue = int(match.group(1))
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
            with os.fdopen(fd, 'rb') as stream:
                info = os.fstat(stream.fileno())
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != owner_uid
                    or (info.st_mode & 0o077)
                    or info.st_nlink != 1
                    or info.st_size > MAX_STATE_FILE_BYTES
                ):
                    raise StartReadyRefused(
                        'start_ready_state_unreadable',
                        f'start-ready record {name} has unsafe ownership, permissions, or size.',
                        {'record': name},
                    )
                raw = stream.read(MAX_STATE_FILE_BYTES + 1)
            if len(raw) > MAX_STATE_FILE_BYTES:
                raise StartReadyRefused(
                    'start_ready_state_unreadable',
                    f'start-ready record {name} exceeds size bound.',
                    {'record': name},
                )
            rec = _parse_json_strict(raw.decode('utf-8', errors='strict'))
        except StartReadyRefused:
            raise
        except (OSError, ValueError, UnicodeDecodeError, RecursionError) as exc:
            raise StartReadyRefused(
                'start_ready_state_unreadable',
                f'start-ready record {name} is unreadable or corrupt: {exc}',
                {'record': name},
            ) from None
        if (
            not isinstance(rec, dict)
            or rec.get('schema') != RECORD_SCHEMA
            or rec.get('project') != env.project
            or rec.get('issue') != expected_issue
            or rec.get('state') not in RECORD_STATES
            or not isinstance(rec.get('worktree'), str)
            or not rec['worktree'].startswith('/')
        ):
            raise StartReadyRefused(
                'start_ready_state_unreadable',
                f'start-ready record {name} failed schema validation.',
                {'record': name},
            )
        pin = rec.get('code_dependency')
        if (pin is not None or rec['state'] == 'sequenced') and (
            not isinstance(pin, dict) or set(pin) != {'issue', 'head', 'tree'}
            or type(pin['issue']) is not int or not 1 <= pin['issue'] <= 9_999_999
            or pin['issue'] == expected_issue
            or any(not isinstance(pin[key], str) or not re.fullmatch(r'[a-f0-9]{40}', pin[key])
                   for key in ('head', 'tree'))
        ):
            raise StartReadyRefused('start_ready_state_unreadable', f'Invalid reviewed dependency in {name}.')
        records.append(rec)
    return records


def _read_state_records_readonly(env: StartReadyEnv) -> list[dict[str, Any]]:
    """Read start-ready state records without creating directories or taking a write lock."""
    dir_fd = _open_state_dir(env.resolved_state_dir(), owner_uid=env.expected_owner_uid(), create=False)
    if dir_fd is None:
        return []
    try:
        return _read_state_records(dir_fd, env=env)
    finally:
        os.close(dir_fd)


def _write_state_record(dir_fd: int, issue_number: int, record: dict[str, Any]) -> None:
    """Atomically persist `issue-<N>.json` in `dir_fd` with mode 0600."""
    try:
        _write_state_json(dir_fd, f'issue-{issue_number}.json', record)
    except OSError as exc:
        raise StartReadyRefused(
            'start_ready_state_unreadable',
            f'Could not persist start-ready record for issue #{issue_number}: {exc}',
            {'issue': issue_number},
        ) from None


def _write_state_json(dir_fd, filename, record):
    tmp_name = f'.tmp-{filename}-{secrets.token_hex(8)}'
    payload = (json.dumps(record, sort_keys=True, indent=2) + '\n').encode('utf-8')
    fd = None
    try:
        fd = os.open(
            tmp_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=dir_fd,
        )
        with os.fdopen(fd, 'wb') as stream:
            fd = None
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except OSError:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(tmp_name, dir_fd=dir_fd)
        raise


@dataclasses.dataclass
class AdmissionAttempt:
    candidate: str | int | None
    admitted: bool = False
    eligible: set | None = None
    journal_eligible: set | None = None
    proved_slots: bool = False
    non_start_reason: str | None = None
    pass_state: str | None = None
    defer_weekly: bool = False
    weekly_recorded: bool = False
    weekly_error: str | None = None
    response: dict[str, Any] | None = None


_WINDOW_FLAG = 'window-freeze.json'
_WINDOW_NAME = re.compile(r'[a-z0-9][a-z0-9_-]{0,47}')


def _active_window(fd, env):
    try:
        record = admission._read_private_json(_WINDOW_FLAG, limit=1024, dir_fd=fd,
                                              owner_uid=env.expected_owner_uid())
        if (isinstance(record, dict) and set(record) == {'window'}
                and isinstance(record['window'], str) and _WINDOW_NAME.fullmatch(record['window'])):
            return record['window']
    except FileNotFoundError:
        return None
    except (ValueError, OSError, RecursionError):
        pass
    raise StartReadyRefused('window_unreadable', 'Cannot verify the Watch freeze record.')


def _freeze_snapshot(env, name, lead):
    rc, out, _ = env.exec(['pod', 'status', '--all', '--json'])
    rows = pod_reads.objectives(rc, out)
    coordinators = [row for row in rows if not pod_reads.FOLDER_NAMESPACE.fullmatch(row.repository)]
    if any(row.problem or not row.run for row in coordinators):
        raise StartReadyRefused('window_incomplete', 'Cannot identify every open coordinator Run.')
    runs = [row.run for row in coordinators]
    if lead in runs or any(
            row.run in runs for row in rows if pod_reads.FOLDER_NAMESPACE.fullmatch(row.repository)):
        raise StartReadyRefused('window_incomplete', 'A coordinator objective is bound to a lead or Analyst Run.')
    terminals = _list_live_local_terminals(env, include_disconnected=True)
    return {
        'window': name, 'lead': lead, 'boot_id': env.current_boot_id(), 'at': env.current_time(),
        'live_workers': sorted(_active_orca_workers(env)),
        'coordinators': [{'repository': row.repository, 'objective': row.objective, 'run': row.run,
                          'worktree': row.worktree, 'dispatches': [d for _, _, d in row.unaccepted if d]}
                         for row in coordinators],
        'terminals': [{key: term.get(key) for key in ('handle', 'incarnationId', 'worktreePath',
                                                      'connected', 'orphaned', 'tabId', 'leafId')}
                      for term in terminals.values()],
    }


def _freeze_notice(env, run, name):
    args = ['orca', 'orchestration', 'send', '--environment', 'local', '--to', 'run:' + run,
            '--type', 'handoff', '--subject', 'Restart window ' + name,
            '--body', 'Freeze for restart window ' + name + '. Finish your current step, save your '
            'continuation in Pod and stay idle until the lead releases the window. Start no new work.',
            '--full', '--json']
    try:
        rc, out, _ = env.exec(args, timeout=15)
        reply = _parse_json_strict(out) if rc == 0 else None
        if c.orca_envelope_problem(reply):
            return None
        result = reply['result']
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        return None
    message = result.get('message')
    receipt = result.get('messageId') or (message.get('id') if isinstance(message, dict) else None)
    return receipt if isinstance(receipt, str) and re.fullmatch(r'msg_[a-zA-Z0-9_-]{1,96}', receipt) else None


def _worker_is_remote(projection):
    host = projection.get('host') if isinstance(projection, dict) else None
    if not isinstance(host, dict) or host.get('kind') != 'remote':
        return False
    host_id = host.get('id')
    return isinstance(host_id, str) and host_id.strip() not in ('', 'unknown', 'local')


def _record_window_blockers(env, fd, snapshots, name, lead, before):
    """Save observations only. A terminal listing cannot prove the saved panes of a tab."""
    from ce_admin_fam_pod import _reply_runtime
    from ce_orca_maintenance import _pages
    from ce_orca_window import HANDLE

    baseline = admission._read_private_json(before, limit=MAX_GH_BYTES, dir_fd=snapshots,
                                            owner_uid=env.expected_owner_uid())
    if not isinstance(baseline, dict) or baseline.get('window') != name or baseline.get('lead') != lead:
        raise StartReadyRefused('window_mismatch', 'Cannot verify the freeze snapshot for this lead.')

    runtime = None

    def read(*words):
        nonlocal runtime, worker_total
        workers = words[:2] == ('orchestration', 'worker-list')
        if not workers and words[:2] != ('terminal', 'list'):
            raise StartReadyRefused('window_incomplete', 'Expected a terminal or worker listing.')
        argv = c.orca_argv('orca', (*words, '--environment', 'local'))
        rc, out, _ = env.exec(argv, timeout=15, all_runs=workers)
        reply = _parse_json_strict(out) if not rc and len(out) <= MAX_GH_BYTES else None
        observed = _reply_runtime(reply)
        if not observed or (runtime is not None and observed != runtime) or c.orca_envelope_problem(reply):
            raise StartReadyRefused('window_incomplete', 'Cannot verify listings from one local Orca runtime.')
        runtime = observed
        if workers:
            page = reply['result'].get('page')
            total = page.get('total') if isinstance(page, dict) else None
            if type(total) is not int or worker_total not in (None, total):
                raise StartReadyRefused('window_incomplete', 'Missing or inconsistent worker count.')
            worker_total = total
        return reply

    seen = set()
    dispatches = {}
    for state in ('active', 'reclaimable', 'retained', 'release_pending', 'release_unknown'):
        worker_total = None
        rows, problem = _pages(read, ('orchestration', 'worker-list', '--terminal-state', state), 'workers')
        if rows is None:
            raise StartReadyRefused('window_incomplete', f'Incomplete worker inventory: {problem}')
        for row in rows:
            run, dispatch, handle = (row.get(k) for k in ('runId', 'dispatchId', 'agentTerminalHandle'))
            if (row.get('terminalState') != state or not isinstance(run, str) or not pod_reads.RUN.fullmatch(run)
                    or not isinstance(dispatch, str) or not HANDLE.fullmatch(dispatch) or dispatch in seen
                    or not isinstance(handle, str) or not HANDLE.fullmatch(handle)):
                raise StartReadyRefused('window_incomplete', 'Incomplete or duplicate worker identity.')
            seen.add(dispatch)
            if _worker_is_remote(row.get('projection')):
                continue
            dispatches[dispatch] = dict(runId=run, dispatchId=dispatch, agentTerminalHandle=handle,
                                        terminalState=state)

    result = read('terminal', 'list', '--limit', '1000')['result']
    terminals = _local_terminal_rows(result, include_disconnected=True)
    if (len(terminals) != result['totalCount'] or len(terminals) > 1000
            or any(not HANDLE.fullmatch(handle) or t.get('executionHostId') != 'local'
                   or type(t.get('orphaned')) is not bool for handle, t in terminals.items())):
        raise StartReadyRefused('window_incomplete', 'Cannot verify all local terminal identities.')
    keys = ('handle', 'worktreeId', 'worktreePath', 'tabId', 'leafId', 'incarnationId', 'ptyId',
            'connected', 'orphaned')
    panes = [{k: t.get(k) for k in keys} for t in terminals.values() if not t['connected'] or t['orphaned']]
    missing = [row for row in dispatches.values() if row['agentTerminalHandle'] not in terminals]
    if _verify_dev_os_lead(env) != lead or _active_window(fd, env) != name:
        raise StartReadyRefused('window_mismatch', 'Lead or active freeze changed during the check.')
    record = dict(window=name, lead=lead, runtime=runtime, at=env.current_time(),
                  terminal_handles=sorted(terminals), held_panes=panes, held_dispatches=missing)
    filename = f'window-{name}-cleanup-{secrets.token_hex(12)}.json'
    _write_state_json(snapshots, filename, record)
    os.fsync(snapshots)
    print(f'Blocker record: {env.resolved_state_dir().with_name(".start-ready-windows") / filename}')
    for pane in panes:
        print(f"Held pane {pane['handle']}: " + ('orphaned' if pane['orphaned'] else 'disconnected'))
    for worker in missing:
        print(f"Held dispatch {worker['dispatchId']} on {worker['runId']}: {worker['agentTerminalHandle']} absent.")
    print('No panes closed or workers changed. Watch remains frozen.')
    return 1 if panes or missing else 0


def _window_command(env, flag, name):
    """Use the same lock as both Watch prepare and submit. Never alter Pod holds or waits."""
    try:
        if env.effective_uid() == 0 or env.effective_uid() != env.expected_owner_uid():
            raise StartReadyRefused('owner_required', 'Run as the repository owner, never root.')
        lead = _verify_dev_os_lead(env)
        with _start_ready_lock(env) as fd, contextlib.ExitStack() as resources:
            active = _active_window(fd, env)
            if flag == '--release-window':
                if active != name:
                    raise StartReadyRefused('window_mismatch', 'No matching Watch freeze.')
                os.unlink(_WINDOW_FLAG, dir_fd=fd)
                os.fsync(fd)
                print(f'Released Watch freeze {name}. Other holds are unchanged.')
                return 0
            if flag == '--cleanup-window' and active != name:
                raise StartReadyRefused('window_mismatch', 'No matching Watch freeze.')
            if active and flag != '--cleanup-window':
                raise StartReadyRefused('window_frozen', f'Watch is already frozen for {active}.')
            # Both Watch readers bound the reservation directory by total entry count.
            # Retain snapshots outside that budget, but reserve old names in either location.
            directory = env.resolved_state_dir().with_name('.start-ready-windows')
            snapshots = _open_state_dir(directory, owner_uid=env.expected_owner_uid())
            resources.callback(os.close, snapshots)
            filename = f'window-{name}-before.json'
            if flag == '--cleanup-window':
                return _record_window_blockers(env, fd, snapshots, name, lead, filename)
            for location in (fd, snapshots):
                try:
                    os.stat(filename, dir_fd=location, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                raise StartReadyRefused('window_used', 'Choose a new window name to preserve the previous snapshot.')
            snapshot = _freeze_snapshot(env, name, lead)
            _write_state_json(snapshots, filename, snapshot)
            os.fsync(snapshots)
            _write_state_json(fd, _WINDOW_FLAG, {'window': name})
            os.fsync(fd)
            print(f'Watch frozen for {name}. Before snapshot saved in {directory / filename}.')
            receipts = {}
            snapshot['notices'] = receipts
            for run in dict.fromkeys(row['run'] for row in snapshot['coordinators']):    # one mail per coordinator
                receipts[run] = _freeze_notice(env, run, name)
                _write_state_json(snapshots, filename, snapshot)
            os.fsync(snapshots)
            failed = [run for run, receipt in receipts.items() if not receipt]
            if failed:
                raise StartReadyRefused('window_mail_failed', 'Watch stays frozen. Unconfirmed Runs: '
                                        + ', '.join(failed) + '. Check delivery before continuing.')
            print(f'Freeze notices sent to {len(receipts)} Runs. Confirm work has stopped before continuing.')
            return 0
    except (StartReadyRefused, OSError, ValueError, RecursionError) as exc:
        print(f'Window command failed: {exc}', file=sys.stderr)
        return 1


_HELD_NON_START_CODES = frozenset({
    'window_frozen',
    'coordinator_complex_label_required', 'coordinator_tier_conflict',
    'host_memory_low',
    'workload_memory_low',
    'pod_build_slots_low',
    'pod_role_held',
    'pod_implement_held',
    'coordinator_no_eligible_route', 'coordinator_tabs_unseen',
    'prepared_route_held',
    'issue_held',
    'issue_overlap',
    'issue_blocked',
    'issue_sequence',
})

_UNRESOLVED_BLOCKER_CODES = {
    'issue dependencies unavailable': 'issue_dependencies_unavailable',
    'installed release evidence unavailable': 'installed_release_evidence_unavailable',
}


def _classify_refusal_non_start(code: str | None) -> str:
    """Classify a Watch non-start refusal code into `held` vs `unavailable`."""
    raw = str(code or '')
    if raw in _HELD_NON_START_CODES or (raw.startswith('pressure_') and not raw.endswith('_unreadable')):
        return 'held'
    return 'unavailable'


@contextlib.contextmanager
def _admission_attempt(env, source, candidate=None, *, count_pass=True, record_only=False):
    """Serialize decisions and journal their outcomes under the existing reservation lock."""
    attempt = AdmissionAttempt(candidate)
    with _start_ready_lock(env) as dir_fd:
        refusal = None
        try:
            if not record_only and source in ('watch_start', 'watch_restart'):
                window = _active_window(dir_fd, env)
                if window:
                    raise StartReadyRefused('window_frozen', f'Watch starts paused for {window}.')
            yield dir_fd, attempt
        except StartReadyRefused as exc:
            refusal = exc
            raise
        finally:
            now = env.current_time()
            journal_elig = attempt.journal_eligible if attempt.journal_eligible is not None else attempt.eligible
            if refusal is not None or attempt.admitted or journal_elig is not None:
                with contextlib.suppress(OSError, ValueError, TypeError, KeyError, RecursionError):
                    rows = admission.journal_rows(dir_fd, env.expected_owner_uid())
                    updated = admission.update_journal(rows, source=source, candidate=attempt.candidate,
                                                       now=now, policy=_POLICY, refusal=refusal,
                                                       eligible=journal_elig, admitted=attempt.admitted)
                    if refusal is not None or rows:
                        _write_state_json(dir_fd, admission.JOURNAL, updated)
            if source == 'watch_start' and not attempt.defer_weekly:
                try:
                    is_gap = (attempt.pass_state == 'unavailable') or (
                        refusal is not None and _classify_refusal_non_start(refusal.code) == 'unavailable'
                    )
                    ns_reason = None
                    if (not attempt.admitted and attempt.eligible and attempt.proved_slots
                            and attempt.pass_state != 'restart'):
                        ns_reason = refusal.code if refusal is not None else (attempt.non_start_reason or 'not_started')
                    counters = admission.read_weekly_counters(dir_fd, env.expected_owner_uid())
                    updated_counters = admission.record_weekly_pass(
                        counters, now=now, never_started_reason=ns_reason, gap=is_gap, count_pass=count_pass,
                    )
                    _write_state_json(dir_fd, admission.WEEKLY_COUNTERS, updated_counters)
                    attempt.weekly_recorded = True
                except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
                    attempt.weekly_error = type(exc).__name__
                    if isinstance(attempt.response, dict):
                        attempt.response['weekly_recorded'] = False
                        attempt.response['weekly_error'] = attempt.weekly_error


def _valid_local_host_scope(scope: Any) -> bool:
    """Require an explicit non-contradictory local hostScope."""
    if not isinstance(scope, dict) or scope.get('hostIds') != ['local']:
        return False
    omitted = scope.get('omittedHostIds')
    return (isinstance(omitted, list)
            and all(isinstance(host, str) for host in omitted)
            and 'local' not in omitted)


def _valid_inventory_paging(answer: dict[str, Any], items: list[Any]) -> bool:
    """Reject truncated, paged, partial-error, or count-mismatched Orca list replies."""
    page = answer.get('page', {})
    if not isinstance(page, dict):
        return False
    for source in (answer, page):
        if (source.get('nextCursor') is not None
                or source.get('hasMore', False) is not False
                or source.get('truncated', False) is not False):
            return False
        partial = source.get('partialHostErrors')
        if partial is not None and (not isinstance(partial, list) or len(partial) > 0):
            return False
        for key in ('total', 'totalCount'):
            count = source.get(key, len(items))
            if type(count) is not int or count != len(items):
                return False
    return True


def _list_live_local_terminals(env: StartReadyEnv, *, include_disconnected=False) -> dict[str, dict[str, Any]]:
    """Read connected local panes, optionally retaining sleeping and orphaned rows for a snapshot."""
    rc, out, err = env.exec(['orca', 'terminal', 'list', '--environment', 'local', '--json'], timeout=15)
    result = _parse_orca_envelope(rc, out, err, code='orca_unavailable', label='orca terminal list')
    return _local_terminal_rows(result, include_disconnected=include_disconnected)


def _local_terminal_rows(result, *, include_disconnected):
    raw_terms = result.get('terminals')
    if (
        not isinstance(raw_terms, list)
        or result.get('truncated') is not False
        or type(result.get('totalCount')) is not int
        or result['totalCount'] != len(raw_terms)
        or not _valid_local_host_scope(result.get('hostScope'))
        or not _valid_inventory_paging(result, raw_terms)
    ):
        raise StartReadyRefused(
            'orca_unavailable',
            'orca terminal list returned an incomplete or truncated local terminal inventory.',
        )
    live: dict[str, dict[str, Any]] = {}
    seen_handles: set[str] = set()
    for row in raw_terms:
        if not isinstance(row, dict):
            raise StartReadyRefused('orca_unavailable', 'orca terminal list returned a malformed terminal row.')
        host_id = row.get('executionHostId', 'local')
        if not isinstance(host_id, str) or not host_id:
            raise StartReadyRefused('orca_unavailable', 'orca terminal list returned a malformed terminal host.')
        if host_id != 'local':
            continue
        handle = row.get('handle')
        connected = row.get('connected')
        orphaned = row.get('orphaned')
        worktree_path = row.get('worktreePath')
        worktree_id = row.get('worktreeId')
        incarnation_id = row.get('incarnationId')
        agent_identity = row.get('agentIdentity')
        if (
            not isinstance(handle, str) or not handle
            or handle in seen_handles
            or type(connected) is not bool
            or (orphaned is not None and type(orphaned) is not bool)
            or (worktree_path is not None and not isinstance(worktree_path, str))
            or (worktree_id is not None and not isinstance(worktree_id, str))
            or (incarnation_id is not None and not isinstance(incarnation_id, str))
            or (agent_identity is not None and not isinstance(agent_identity, str))
        ):
            raise StartReadyRefused('orca_unavailable', 'orca terminal list returned a malformed local terminal row.')
        seen_handles.add(handle)
        if include_disconnected or (connected is True and orphaned is not True):
            live[handle] = row
    return live


@dataclasses.dataclass(frozen=True)
class CoordinatorCounts:
    """Breakdown of open repo coordinators into working, waiting/parked, and resumable."""

    working: int
    waiting_or_parked: int
    resumable: int
    working_issues: list[int]
    working_objectives: list[str]
    resumable_objectives: list[str]


def _objective_is_waiting_or_parked(row: pod_reads.Row) -> bool:
    """Return True only when Pod proved an unmet external or parked wait on this open objective."""
    if row.problem is not None or row.waits is None:
        return False
    return any(
        wait.type in WAITING_OR_PARKED_WAIT_TYPES or wait.value.startswith('parked:')
        for wait in row.waits
    )


def _is_live_coordinator_terminal(term: dict[str, Any]) -> bool:
    """Return True when a live local Orca terminal is a non-worker agent pane."""
    agent_identity = term.get('agentIdentity')
    if not isinstance(agent_identity, str) or not agent_identity.strip():
        return False
    import ce_coordinator_launch as launch

    return not launch._is_worker_terminal(term)


def _worktree_has_live_coordinator_pane(
    worktree_path: str | None,
    live_terminals: dict[str, dict[str, Any]],
) -> bool:
    """Return True when `live_terminals` contains a live coordinator pane in `worktree_path`."""
    if not isinstance(worktree_path, str) or not worktree_path:
        return False
    target = os.path.normpath(worktree_path)
    for term in live_terminals.values():
        term_wt = term.get('worktreePath')
        if (
            isinstance(term_wt, str)
            and term_wt
            and os.path.normpath(term_wt) == target
            and _is_live_coordinator_terminal(term)
        ):
            return True
    return False


def _record_has_live_coordinator_pane(
    rec: dict[str, Any],
    live_terminals: dict[str, dict[str, Any]],
) -> bool:
    """Return True when a launched start-ready record has a live coordinator pane in Orca."""
    handle = rec.get('terminal_handle')
    if isinstance(handle, str) and handle in live_terminals:
        term = live_terminals[handle]
        expected_inc = rec.get('incarnation_id')
        if not expected_inc or term.get('incarnationId') in (None, expected_inc):
            import ce_coordinator_launch as launch

            if not launch._is_worker_terminal(term):
                return True
    return _worktree_has_live_coordinator_pane(rec.get('worktree'), live_terminals)


def _objective_has_live_coordinator_pane(
    row: pod_reads.Row,
    live_terminals: dict[str, dict[str, Any]],
) -> bool:
    """Return True when an open Pod objective has a live coordinator pane in its worktree."""
    return _worktree_has_live_coordinator_pane(row.worktree, live_terminals)


def _coordinator_handle(conn, run_id: str) -> str | None:
    run_row = conn.execute('SELECT coordinator_handle FROM runs WHERE id = ?', (run_id,)).fetchone()
    handle = run_row['coordinator_handle'] if run_row is not None else None
    return handle if isinstance(handle, str) and handle.strip() else None


def _seated_objectives(env, pod_rows, live_terminals) -> set[str]:
    """Objectives whose Run a live agent tab holds, wherever that tab sits: one seat may hold several jobs."""
    import sqlite3

    try:
        with contextlib.closing(c._open_orca_db_ro(env.resolved_orca_db())) as conn:
            return {row.objective for row in pod_rows if row.run and pod_reads.key(row.repository) == pod_reads.key(env.repo_slug)
                    and _is_live_coordinator_terminal(live_terminals.get(_coordinator_handle(conn, row.run)) or {})}
    except (OSError, sqlite3.Error):
        return set()


def _count_working_coordinators(
    active_records: list[dict[str, Any]],
    pod_rows: list[pod_reads.Row],
    open_by_issue: dict[int, list[str]],
    repo_slug: str,
    live_terminals: dict[str, dict[str, Any]] | None = None,
    restart_records=(),
    seated: set[str] | frozenset[str] = frozenset(),
) -> CoordinatorCounts:
    """Count working, waiting/parked, and resumable coordinators across records and open repo Pod objectives."""
    terminals = live_terminals or {}
    repo_key = pod_reads.key(repo_slug)
    repo_rows_by_obj: dict[str, pod_reads.Row] = {}
    for row in pod_rows:
        if row.problem is None and (
            row.repository == repo_slug or pod_reads.key(row.repository) == repo_key
        ):
            repo_rows_by_obj[row.objective] = row

    working_count = 0
    waiting_or_parked_count = 0
    resumable_count = 0
    working_issues: list[int] = []
    working_objectives: list[str] = []
    resumable_objectives: list[str] = []
    covered_objectives: set[str] = set()
    covered_worktrees: set[str] = set()

    # A prepared restart already owns the shared seat, even if a prior start record says it was resumable,
    # unless it is unsubmitted, conclusively obsolete (objective dropped/Run changed), and its pane is proved gone.
    pod_clean = all(row.problem is None for row in pod_rows)
    for record in restart_records:
        if record['state'] not in ('reserved', 'unknown'):
            continue
        oid = record['objective']
        if (live_terminals is not None and pod_clean
                and record.get('source') == 'watch' and record.get('state') == 'unknown'
                and record.get('prepared') is True and not record.get('prompt_attempted')
                and not _prepared_pane_live(record, live_terminals)):
            live_row = repo_rows_by_obj.get(oid)
            if live_row is None or live_row.run != record.get('run'):
                continue
        worktree = os.path.normpath(record['worktree'])
        if oid not in covered_objectives and worktree not in covered_worktrees:
            working_count += 1
        covered_objectives.add(oid)
        covered_worktrees.add(worktree)
        working_objectives.append(oid)

    restart_objectives = covered_objectives.copy()
    restart_worktrees = covered_worktrees.copy()
    for rec in active_records:
        wt_path = rec.get('worktree')
        norm_wt = os.path.normpath(wt_path) if isinstance(wt_path, str) and wt_path else None
        obj_ids = open_by_issue.get(rec['issue'], [])
        if norm_wt in restart_worktrees or restart_objectives.intersection(obj_ids):
            working_issues.append(rec['issue'])
            covered_objectives.update(obj_ids)
            if norm_wt is not None:
                covered_worktrees.add(norm_wt)
            continue
        if rec['state'] in ('reserved', 'unknown'):
            if norm_wt is not None:
                covered_worktrees.add(norm_wt)
            covered_objectives.update(obj_ids)
            working_count += 1
            working_issues.append(rec['issue'])
            working_objectives.extend(obj_ids)
            continue
        # state == 'launched'
        matched_rows = [repo_rows_by_obj[oid] for oid in obj_ids if oid in repo_rows_by_obj]
        if obj_ids and len(matched_rows) == len(obj_ids) and all(_objective_is_waiting_or_parked(r) for r in matched_rows):
            if norm_wt is not None:
                covered_worktrees.add(norm_wt)
            covered_objectives.update(obj_ids)
            waiting_or_parked_count += 1
            continue
        has_live_pane = (
            _record_has_live_coordinator_pane(rec, terminals)
            or any(r.objective in seated or _objective_has_live_coordinator_pane(r, terminals) for r in matched_rows)
        )
        if has_live_pane:
            if norm_wt is not None:
                covered_worktrees.add(norm_wt)
            covered_objectives.update(obj_ids)
            working_count += 1
            working_issues.append(rec['issue'])
            working_objectives.extend(obj_ids)
        elif obj_ids:
            if norm_wt is not None:
                covered_worktrees.add(norm_wt)
            covered_objectives.update(obj_ids)
            resumable_count += 1
            resumable_objectives.extend(
                oid for oid in obj_ids
                if oid not in repo_rows_by_obj or not _objective_is_waiting_or_parked(repo_rows_by_obj[oid])
            )

    for oid, row in sorted(repo_rows_by_obj.items()):
        if oid in covered_objectives:
            continue
        live = oid in seated or _objective_has_live_coordinator_pane(row, terminals)
        if isinstance(row.worktree, str) and row.worktree and os.path.normpath(row.worktree) in covered_worktrees:
            if live and not _objective_is_waiting_or_parked(row):
                working_objectives.append(oid)  # its seat is counted already
            continue
        if _objective_is_waiting_or_parked(row):
            waiting_or_parked_count += 1
        elif live:
            working_count += 1
            working_objectives.append(oid)
        else:
            resumable_count += 1
            resumable_objectives.append(oid)

    return CoordinatorCounts(
        working=working_count,
        waiting_or_parked=waiting_or_parked_count,
        resumable=resumable_count,
        working_issues=sorted(set(working_issues)),
        working_objectives=sorted(set(working_objectives)),
        resumable_objectives=sorted(set(resumable_objectives)),
    )


def _has_verified_coordinator_receipt(
    rec: dict[str, Any],
    *,
    live_terminals: dict[str, dict[str, Any]],
    env: StartReadyEnv,
) -> bool:
    """Return True when a valid owner-owned `.coordinator` launch receipt proves the recorded start ran."""
    if callable(env.receipt_checker):
        return bool(env.receipt_checker(rec, live_terminals))

    handle = rec.get('terminal_handle')
    worktree = rec.get('worktree')
    if not isinstance(handle, str) or not handle or not isinstance(worktree, str) or not worktree:
        return False

    import ce_agents
    import ce_coordinator_launch as launch
    from ce_roles_thin import RecordError, read_status_file

    if not launch.HANDLE.fullmatch(handle):
        return False
    try:
        status_path = launch.coordinator_status_path(worktree, handle)
        receipt = read_status_file(status_path)
    except (OSError, ValueError, KeyError, TypeError, launch.Refused, RecordError):
        return False
    if not launch._valid_coordinator_record(receipt):
        return False

    term = receipt['terminal']
    if term.get('handle') != handle:
        return False
    if os.path.normpath(term.get('worktreePath', '')) != os.path.normpath(worktree):
        return False

    expected_inc = rec.get('incarnation_id')
    if isinstance(expected_inc, str) and expected_inc and term.get('incarnationId') != expected_inc:
        return False

    expected_boot = rec.get('boot_id')
    if isinstance(expected_boot, str) and expected_boot and receipt.get('boot_id') != expected_boot:
        return False

    route = rec.get('route')
    if 'tier' in rec and (receipt.get('tier') != rec['tier'] or receipt['route'] != route):
        return False
    if isinstance(route, dict) and isinstance(route.get('agent'), str) and route['agent']:
        if ce_agents.normalize(receipt['route']['agent']) != ce_agents.normalize(route['agent']):
            return False

    live_term = live_terminals.get(handle)
    if live_term is not None:
        live_inc = live_term.get('incarnationId')
        if isinstance(live_inc, str) and live_inc and live_inc != term.get('incarnationId'):
            return False
        live_agent = live_term.get('agentIdentity')
        if isinstance(live_agent, str) and live_agent.strip():
            if ce_agents.normalize(live_agent) != ce_agents.normalize(receipt['route']['agent']):
                return False

    return True


# A start that never saved its tab is let go only after this time. Every command it sent has a shorter limit.
LOST_START_SECONDS = 600


def _start_left_no_tab(rec, terminals, now) -> bool:
    """Whether a start or Watch restart ended without saving a tab and Orca lists none in its folder (#1304).

    Call it under the start lock: a start holds that lock until it saves its result. `terminals` is the complete list,
    with sleeping and disconnected tabs."""
    started, worktree = rec.get('started_at'), rec.get('worktree')
    if (rec['state'] not in ('reserved', 'unknown') or type(started) not in (int, float) or not math.isfinite(started)
            or now - started < LOST_START_SECONDS or not isinstance(worktree, str) or rec.get('terminal_handle') is not None):
        return False
    if any(not row.get('worktreePath') and not row.get('worktreeId') for row in terminals.values()):
        return False    # A tab of unknown place could be its tab.
    path = os.path.normpath(worktree)
    return not any(os.path.normpath(row.get('worktreePath') or '') == path
                   or str(row.get('worktreeId') or '').endswith('::' + path) for row in terminals.values())


def _lost_starts(records, env) -> list[dict[str, Any]]:
    now = env.current_time()
    lost = [rec for rec in records if _start_left_no_tab(rec, {}, now)]
    every = _list_live_local_terminals(env, include_disconnected=True) if lost else {}
    return [rec for rec in lost if _start_left_no_tab(rec, every, now)]


def _settle_unknown_record(
    rec: dict[str, Any],
    *,
    live_terminals: dict[str, dict[str, Any]],
    open_by_issue: dict[int, list[str]],
    open_issue_numbers: set[int],
    env: StartReadyEnv,
    no_tab: bool = False,
) -> tuple[str, str, str] | None:
    """Return `(new_state, reason, detail)` when real evidence settles an `unknown` record, else None.

    Evidence precedence:
    1. Open Pod objective bound to the issue -> `launched` (`pod_objective_open`).
    2. Non-watch record with a later verified `.coordinator` receipt -> `launched` (`verified_receipt`).
       (Watch's two-step prepare/submit flow writes the receipt before `submit_watch_start` sends the prompt.)
    3. Issue absent from GitHub's complete open-issue list -> `failed_no_effect` (`issue_closed`).
    4. Recorded terminal absent from Orca's complete local terminal inventory (and no live coordinator
       pane in the record's worktree) -> `failed_no_effect` (`terminal_gone`).
    5. No terminal was recorded and `no_tab` is proved -> `failed_no_effect` (`no_tab`).
    """
    issue_num = rec['issue']
    objectives = open_by_issue.get(issue_num, [])
    if objectives:
        joined = ', '.join(objectives)
        return (
            'launched',
            'pod_objective_open',
            f'Settled from unknown to launched: open Pod objective ({joined}).',
        )

    if rec.get('source') != 'watch' and _has_verified_coordinator_receipt(
        rec, live_terminals=live_terminals, env=env,
    ):
        handle = rec.get('terminal_handle')
        return (
            'launched',
            'verified_receipt',
            f'Settled from unknown to launched: verified coordinator receipt for {handle}.',
        )

    if issue_num not in open_issue_numbers:
        return (
            'failed_no_effect',
            'issue_closed',
            f'Settled from unknown to failed_no_effect: GitHub issue #{issue_num} is closed.',
        )

    handle = rec.get('terminal_handle')
    if isinstance(handle, str) and handle and not _record_has_live_coordinator_pane(rec, live_terminals):
        return (
            'failed_no_effect',
            'terminal_gone',
            f'Settled from unknown to failed_no_effect: recorded terminal {handle} is gone from Orca.',
        )
    if not handle and no_tab:
        return ('failed_no_effect', 'no_tab',
                f'Settled from {rec["state"]} to failed_no_effect: the start saved no tab and Orca lists none for it.')

    return None


def _record_is_live(
    rec: dict[str, Any],
    *,
    live_terminals: dict[str, dict[str, Any]],
    open_by_issue: dict[int, list[str]],
) -> bool:
    """Return True if a command-started coordinator record still occupies a live slot or reservation."""
    state = rec['state']
    if state in ('reserved', 'unknown'):
        return True
    if state in ('failed_no_effect', 'sequenced'):
        return False
    # state == 'launched'
    if rec['issue'] in open_by_issue:
        return True
    return _record_has_live_coordinator_pane(rec, live_terminals)


def _read_pod_config(env: StartReadyEnv) -> dict[str, Any]:
    """Read `pod config --json` strictly."""
    rc, out, err = env.exec(['pod', 'config', '--json'], timeout=15)
    if rc != 0:
        detail: dict[str, Any] = {'rc': rc}
        if err:
            detail['stderr'] = err.strip()[:300]
        raise StartReadyRefused('pod_config_unreadable', f'pod config --json failed (exit {rc}).', detail)
    if not isinstance(out, str) or len(out.encode('utf-8')) > MAX_GH_BYTES:
        raise StartReadyRefused('pod_config_unreadable', 'pod config --json output is missing or oversized.')
    try:
        cfg = _parse_json_strict(out)
    except (ValueError, RecursionError):
        raise StartReadyRefused('pod_config_unreadable', 'pod config --json returned malformed JSON.') from None
    if not isinstance(cfg, dict):
        raise StartReadyRefused('pod_config_unreadable', 'pod config --json did not return a JSON object.')
    return cfg


def _active_orca_workers(env: StartReadyEnv) -> set[tuple[str, str]]:
    """Proven all-Runs census of live local Orca worker `(runId, dispatchId)` pairs matching Pod's capacity contract."""
    active: set[tuple[str, str]] = set()
    budget = WORKER_PAGE_BUDGET
    for terminal_state in ('active', 'retained'):
        seen: set[str] = set()
        cursors: set[str] = set()
        cursor: str | None = None
        listed = 0
        total: int | None = None
        while budget > 0:
            budget -= 1
            cmd = [
                'orca', 'orchestration', 'worker-list',
                '--environment', 'local',
                '--terminal-state', terminal_state,
                '--limit', str(WORKER_PAGE_SIZE),
                '--full', '--json',
            ]
            if cursor is not None:
                cmd.extend(['--cursor', cursor])
            rc, out, err = env.exec(cmd, timeout=15, all_runs=True)
            result = _parse_orca_envelope(
                rc, out, err,
                code='pod_capacity_unreadable',
                label=f'orca orchestration worker-list ({terminal_state})',
            )
            rows = result.get('workers')
            scope = result.get('scope')
            page = result.get('page')
            if (
                not isinstance(scope, dict)
                or scope.get('source') != 'all'
                or not isinstance(rows, list)
                or not isinstance(page, dict)
                or len(rows) > WORKER_PAGE_SIZE
                or result.get('partialHostErrors')
                or result.get('truncated')
                or type(page.get('total')) is not int
                or page['total'] < 0
                or total not in (None, page['total'])
            ):
                raise StartReadyRefused(
                    'pod_capacity_unreadable',
                    'Orca did not prove a complete all-Runs count of live workers.',
                )
            total = page['total']
            listed += len(rows)
            more = page.get('hasMore')
            cursor = page.get('nextCursor')
            if (
                listed > total
                or more is not (listed < total)
                or 'nextCursor' not in page
                or (more and (len(rows) != WORKER_PAGE_SIZE or not isinstance(cursor, str) or not cursor or cursor in cursors))
                or (not more and cursor is not None)
            ):
                raise StartReadyRefused(
                    'pod_capacity_unreadable',
                    'Orca returned inconsistent pagination while counting live workers.',
                )
            for row in rows:
                if not isinstance(row, dict) or row.get('terminalState') != terminal_state:
                    raise StartReadyRefused('pod_capacity_unreadable', 'Orca returned a malformed worker row.')
                run_id, dispatch_id = row.get('runId'), row.get('dispatchId')
                if (
                    not isinstance(run_id, str) or not run_id
                    or not isinstance(dispatch_id, str) or not dispatch_id
                    or dispatch_id in seen
                ):
                    raise StartReadyRefused('pod_capacity_unreadable', 'Orca returned invalid or duplicate worker identity.')
                seen.add(dispatch_id)
                projection = row.get('projection')
                if not isinstance(projection, dict):
                    projection = {}
                if _worker_is_remote(projection):
                    continue
                liveness = projection.get('liveness')
                verdict = liveness.get('verdict') if isinstance(liveness, dict) else None
                if verdict != 'live':
                    continue
                active.add((run_id, dispatch_id))
            if not more:
                break
            cursors.add(cursor)
        else:
            raise StartReadyRefused(
                'pod_capacity_unreadable',
                f'Orca worker list exceeded the {WORKER_PAGE_BUDGET}-page limit.',
            )
    return active


def _check_pod_role_holds(pod_config: dict[str, Any]) -> None:
    """Validate installed Pod `role_holds` shape and refuse `implement` hold or malformed data."""
    if 'role_holds' not in pod_config:
        raise StartReadyRefused(
            'pod_config_unreadable',
            'Pod role_holds is missing from pod config --json.',
        )
    raw_holds = pod_config['role_holds']
    if not isinstance(raw_holds, list):
        raise StartReadyRefused(
            'pod_config_unreadable',
            'Pod role_holds in pod config --json must be a JSON array.',
        )
    seen_roles: set[str] = set()
    implement_hold: dict[str, Any] | None = None
    for entry in raw_holds:
        if not isinstance(entry, dict):
            raise StartReadyRefused(
                'pod_config_unreadable',
                'Pod role_holds contains a non-object entry.',
            )
        role = entry.get('role')
        owner = entry.get('owner')
        reason = entry.get('reason')
        if (
            'role' not in entry
            or 'owner' not in entry
            or not isinstance(role, str) or not role or role != role.strip()
            or role in seen_roles
            or not isinstance(owner, str) or not owner.strip()
            or (reason is not None and not isinstance(reason, str))
        ):
            raise StartReadyRefused(
                'pod_config_unreadable',
                'Pod role_holds contains a malformed role-hold entry.',
            )
        seen_roles.add(role)
        if role == 'implement':
            implement_hold = entry
    if implement_hold is not None:
        owner = implement_hold['owner'].strip()
        reason = (implement_hold.get('reason') or '').strip()
        suffix = f': {reason}' if reason else ''
        raise StartReadyRefused(
            'pod_implement_held',
            f'Pod implement role is held by {owner}{suffix}.',
            {
                'role': 'implement',
                'owner': owner,
                'reason': reason or None,
            },
        )


def _check_pod_build_slots(
    pod_config: dict[str, Any],
    pod_rows: list[pod_reads.Row],
    *,
    env: StartReadyEnv,
) -> dict[str, int]:
    """Verify at least `MIN_FREE_BUILD_SLOTS` free Pod build slots using proven active census and caps."""
    total_cap = pod_config.get('max_active_workers')
    by_role = pod_config.get('max_active_workers_by_role')
    if (
        type(total_cap) is not int or total_cap <= 0
        or not isinstance(by_role, dict)
        or type(by_role.get('implement')) is not int or by_role['implement'] <= 0
    ):
        raise StartReadyRefused(
            'pod_capacity_unreadable',
            'Pod worker caps (max_active_workers and max_active_workers_by_role.implement) are missing or invalid.',
        )
    total_cap = min(total_cap, _POLICY['pod_total_cap'])
    implement_cap = min(by_role['implement'], _POLICY['pod_build_cap'])
    live_workers = _active_orca_workers(env)

    # Map (run_id, dispatch_id) -> Pod assignment role from `pod status --all --json`.
    dispatch_roles: dict[tuple[str, str], str] = {}
    if live_workers:
        for row in pod_rows:
            if row.problem is not None:
                continue
            if row.assignment_records is None:
                raise StartReadyRefused(
                    'pod_capacity_unreadable',
                    f'Pod status row for {row.objective} lacks assignment_records needed to classify active workers.',
                    {'objective': row.objective},
                )
            role_by_assignment: dict[str, str] = {}
            for rec in row.assignment_records:
                if isinstance(rec, dict) and isinstance(rec.get('assignment'), str) and isinstance(rec.get('role'), str):
                    role_by_assignment[rec['assignment']] = rec['role']
            if isinstance(row.run, str) and row.run:
                for assignment_id, _task_id, dispatch_id in row.unaccepted:
                    if isinstance(dispatch_id, str) and dispatch_id:
                        role = role_by_assignment.get(assignment_id)
                        if role is not None:
                            dispatch_roles[(row.run, dispatch_id)] = role

    investigate_in_total = 'investigate' in by_role
    active_total = 0
    active_implement = 0
    for key in live_workers:
        role = dispatch_roles.get(key)
        if role != 'investigate' or investigate_in_total:
            active_total += 1
        # Unclassified live workers conservatively count toward implement slots so free slots are never overstated.
        if role == 'implement' or role is None:
            active_implement += 1

    free_host = total_cap - active_total
    free_implement = implement_cap - active_implement
    free_build_slots = min(free_host, free_implement)
    if free_build_slots < MIN_FREE_BUILD_SLOTS:
        raise StartReadyRefused(
            'pod_build_slots_low',
            (
                f'Pod has only {free_build_slots} free build slot(s) '
                f'(implement {active_implement}/{implement_cap}, host {active_total}/{total_cap}; '
                f'requires at least {MIN_FREE_BUILD_SLOTS}).'
            ),
            {
                'free_build_slots': free_build_slots,
                'active_implement': active_implement,
                'implement_cap': implement_cap,
                'active_total': active_total,
                'total_cap': total_cap,
                'required': MIN_FREE_BUILD_SLOTS,
                'observed': free_build_slots,
                'limit': MIN_FREE_BUILD_SLOTS,
                'unit': 'slots',
            },
        )
    return {
        'free_build_slots': free_build_slots,
        'active_implement': active_implement,
        'implement_cap': implement_cap,
        'active_total': active_total,
        'total_cap': total_cap,
    }


def _host_load(env: StartReadyEnv) -> dict[str, Any]:
    """CPU load is advisory, including when it is unavailable."""
    try:
        if callable(env.load_reader):
            reading = env.load_reader()
        else:
            reading = (os.getloadavg()[0], os.cpu_count())
    except OSError:
        return {'available': False}

    if not isinstance(reading, tuple) or len(reading) != 2:
        return {'available': False}
    load_1m, cpu_count = reading
    if (
        type(load_1m) not in (int, float)
        or not math.isfinite(load_1m)
        or load_1m < 0
        or type(cpu_count) is not int
        or cpu_count < 1
    ):
        return {'available': False}
    return {'available': True, 'load_1m': float(load_1m), 'cpu_count': cpu_count}


MEMORY_REFUSALS = frozenset({'delivery_policy_unreadable', 'memory_unreadable', 'host_memory_low', 'workload_memory_low'})
PRESSURE_REFUSALS = frozenset({
    'pressure_host_memory_some',
    'pressure_host_memory_full',
    'pressure_host_io_full',
    'pressure_workload_memory_some',
    'pressure_workload_memory_full',
    'pressure_workload_io_full',
    'pressure_state_unreadable',
    'pressure_calibration_unreadable',
})
PREPARED_REFUSALS = MEMORY_REFUSALS | PRESSURE_REFUSALS | {
    'window_frozen', 'window_unreadable',
    'coordinator_complex_label_required', 'coordinator_tier_conflict',
    'prepared_route_held', 'pod_config_unreadable', 'pod_implement_held', 'restart_already_adopted',
    'coordinator_quota_unreadable',
}


def _read_admission_policy(env):
    try:
        return (_POLICY if env.memory_reader is not None else
                read_policy(c.INSTALLED / 'templates/delivery-policy.json'))
    except (OSError, ValueError, RecursionError):
        raise StartReadyRefused('delivery_policy_unreadable', 'Installed delivery policy is unavailable or invalid.') from None


def _check_memory(env, *, policy=None):
    policy = _read_admission_policy(env) if policy is None else policy
    try:
        available, workload = (env.memory_reader or admission.read_memory)()
        if type(available) is not int or available < 0 or (workload is not None and type(workload) is not int):
            raise ValueError('Invalid memory counters')
    except (OSError, ValueError, TypeError):
        raise StartReadyRefused('memory_unreadable', 'Required host or workload memory reading is unavailable.') from None

    host_floor = policy['host_memory_floor_gib']
    workload_floor = policy['workload_memory_floor_gib']
    for name, observed, floor in (('host', available, host_floor), ('workload', workload, workload_floor)):
        if observed is not None and observed < floor * admission.GIB:
            raise StartReadyRefused(f'{name}_memory_low',
                                    f'{name.capitalize()} memory headroom is {observed / admission.GIB:.2f} GiB. Requires {floor} GiB.',
                                    {'observed': observed, 'limit': floor * admission.GIB, 'unit': 'bytes'})
    return {'available_bytes': available, 'minimum_available_bytes': host_floor * admission.GIB,
            'workload_headroom_bytes': workload, 'minimum_workload_headroom_bytes': workload_floor * admission.GIB}


def _check_pressure(env, *, dir_fd=None, policy=None, read_only=False):
    policy = _read_admission_policy(env) if policy is None else policy
    owner_uid = env.expected_owner_uid()
    local_fd = None
    fd = dir_fd
    try:
        if fd is None:
            local_fd = _open_state_dir(env.resolved_state_dir(), owner_uid=owner_uid, create=False)
            fd = local_fd
        writer = _write_state_json if (dir_fd is not None and not read_only) else None
        result = admission.observe_pressure(
            fd, owner_uid,
            calibration_path=env.resolved_calibration_path(),
            host=env.current_host(),
            boot_id=env.current_boot_id(),
            policy=policy,
            write=writer,
            memory_reader=env.memory_reader,
            pressure_reader=env.pressure_reader,
            monotonic=env.monotonic,
        )
    except StartReadyRefused:
        raise
    except (OSError, ValueError, TypeError, RecursionError):
        raise StartReadyRefused(
            'pressure_state_unreadable',
            'Delivery pressure state is unreadable or unsafe.',
        ) from None
    finally:
        if local_fd is not None:
            os.close(local_fd)
    refusal = result.get('refusal')
    if refusal is not None:
        raise StartReadyRefused(
            refusal['code'],
            f"Delivery pressure hold active ({refusal['code']}: {refusal['observed']}% >= {refusal['limit']}%).",
            dict(refusal),
        )
    if not result.get('calibration_available', True):
        raise StartReadyRefused(
            'pressure_calibration_unreadable',
            'Delivery pressure calibration record is unreadable or unsafe.',
        )
    return result


def _admission_status(env):
    policy = None
    try:
        policy = _read_admission_policy(env)
        result = {'memory': _check_memory(env, policy=policy)}
    except StartReadyRefused as exc:
        result = {'memory': {'code': exc.code, 'message': exc.message, **exc.detail}}
    result['load'] = _host_load(env)
    try:
        result['pressure'] = _check_pressure(env, policy=policy, read_only=True)
    except StartReadyRefused as exc:
        result['pressure'] = {'code': exc.code, 'message': exc.message, **exc.detail}
    try:
        fd = _open_state_dir(env.resolved_state_dir(), owner_uid=env.expected_owner_uid(), create=False)
        try:
            rows = admission.journal_rows(fd, env.expected_owner_uid())
        finally:
            if fd is not None:
                os.close(fd)
        result['refusals'] = [row for row in rows if row.get('active') is True]
    except (StartReadyRefused, OSError, ValueError, RecursionError):
        result['refusals'] = None
    return result


def _ensure_worktree_absent(worktree_path: pathlib.Path) -> None:
    """Refuse every pre-existing issue worktree path (including symlinks, dangling or otherwise)."""
    try:
        os.lstat(worktree_path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise StartReadyRefused(
            'worktree_unreadable',
            f'Cannot inspect issue worktree path {worktree_path}: {exc}',
            {'worktree': str(worktree_path)},
        ) from None

    raise StartReadyRefused(
        'worktree_exists',
        f'Issue worktree path {worktree_path} already exists; refusing to reuse or adopt it.',
        {'worktree': str(worktree_path)},
    )


def _registered_issue_numbers(tree: dict[str, Any], repo_slug: str) -> set[int]:
    qualified: set[int] = set()
    linked = tree.get('linkedIssue')
    items = tree.get('linkedItems')
    if ('linkedIssue' not in tree
            or (linked is not None and (type(linked) is not int or not 1 <= linked <= 9_999_999))
            or not isinstance(items, list)):
        raise StartReadyRefused('orca_unavailable', 'Orca returned malformed worktree issue links.')
    legacy = {linked} if linked is not None else set()
    has_qualified_issue = False
    for item in items:
        if not isinstance(item, dict):
            raise StartReadyRefused('orca_unavailable', 'Orca returned a malformed worktree link.')
        url = item.get('url')
        github = item.get('provider') == 'github'
        kind = item.get('type')
        number = item.get('number')
        if url is None and github and kind in ('issue', 'pr'):
            if type(number) is not int or not 1 <= number <= 9_999_999:
                raise StartReadyRefused('orca_unavailable', 'Orca returned a malformed GitHub link number.')
            if kind == 'issue':
                legacy.add(number)
            continue
        if not isinstance(url, str) or not url.startswith(('https://', 'http://')):
            raise StartReadyRefused('orca_unavailable', 'Orca returned a malformed worktree link URL.')
        try:
            host = urlsplit(url).hostname
        except ValueError:
            host = None
        if not host:
            raise StartReadyRefused('orca_unavailable', 'Orca returned a malformed worktree link host.')
        match = GITHUB_LINK_RE.fullmatch(url)
        if (github or host.rstrip('.').lower() in ('github.com', 'www.github.com')) and not match:
            raise StartReadyRefused('orca_unavailable', 'Orca returned a malformed GitHub URL.')
        if not match:
            continue
        issue_link = match[2].lower() == 'issues'
        expected_kind = 'issue' if issue_link else 'pr'
        url_number = int(match[3])
        if ((kind is not None and kind != expected_kind)
                or ('number' in item and (type(number) is not int or number != url_number))):
            raise StartReadyRefused('orca_unavailable', 'Orca returned inconsistent GitHub link bindings.')
        if issue_link:
            has_qualified_issue = True
            if match[1].lower() == repo_slug.lower():
                qualified.add(url_number)
    if has_qualified_issue:
        return qualified
    if legacy:
        return legacy
    # Older tasks use the OS display-name convention without a GitHub link.
    display = tree.get('displayName')
    if 'displayName' not in tree or (display is not None and not isinstance(display, str)):
        raise StartReadyRefused('orca_unavailable', 'Orca returned a malformed worktree display name.')
    match = ISSUE_DISPLAY_RE.search(display) if isinstance(display, str) else None
    return {int(match[1] or match[2])} if match else set()


def _seated_issue_reasons(
    env: StartReadyEnv, issues: set[int], *,
    live_terminals: dict[str, dict[str, Any]] | None = None, own_worktree: pathlib.Path | None = None,
    local_run_records: bool = False,
) -> dict[int, str]:
    """Find issue-bound local worktrees, live Run holders and sleeping agents before admitting a start.

    Orca sends neither `address` nor `hasLivePty` for the agent of a sleeping tab. Its seat still counts as taken."""
    from ce_coordinator_launch import HANDLE, RUN_LIST_MAX_PAGES, RUN_LIST_PAGE_LIMIT, is_worker_title
    from ce_orca_names import ORCA_SNAPSHOT_LIMIT, _rows

    if not issues:
        return {}
    orca = ['orca', 'worktree', 'ps', '--environment', 'local', '--limit', str(ORCA_SNAPSHOT_LIMIT), '--json']
    result = _parse_orca_envelope(*env.exec(orca, timeout=15), code='orca_unavailable', label='orca worktree ps')
    try:
        worktrees = _rows(result, 'worktrees')
    except ValueError:
        raise StartReadyRefused('orca_unavailable', 'Orca worktree inventory is incomplete.') from None

    root = env.resolved_worktrees_root() / env.project
    hosts = set(result['hostScope']['hostIds'])
    reasons: dict[int, str] = {}
    live_paths: dict[str, str] = {}
    asleep: dict[str, str] = {}      # The pane key of a sleeping agent and its folder.
    for tree in worktrees:
        if not isinstance(tree, dict) or not isinstance(tree.get('path'), str):
            raise StartReadyRefused('orca_unavailable', 'Orca worktree inventory is malformed.')
        host = tree.get('hostId')
        if not isinstance(host, str) or host not in hosts:
            raise StartReadyRefused('orca_unavailable', 'An Orca worktree lacks a valid host binding.')
        if host != 'local':
            continue
        raw_path = tree['path']
        path = pathlib.Path(raw_path)
        main = tree.get('isMainWorktree')
        if (not path.is_absolute() or raw_path.startswith('//') or os.path.normpath(raw_path) != raw_path
                or type(main) is not bool or (main and path.parent == root)):
            raise StartReadyRefused('orca_unavailable', 'An Orca worktree lacks a valid path or main-worktree binding.')
        if path.parent != root or path == own_worktree or main:
            continue
        registered = _registered_issue_numbers(tree, env.repo_slug)
        canonical = ISSUE_OBJECTIVE_RE.fullmatch(path.name)
        if canonical:
            registered.add(int(canonical[1]))
        for number in issues & registered:
            if live_terminals is None:
                reasons.setdefault(number, f'registered task worktree ({path.name})')
            elif _worktree_has_live_coordinator_pane(str(path), live_terminals):
                reasons.setdefault(number, f'live coordinator ({path.name})')
        agents = tree.get('agents')
        if not isinstance(agents, list) or any(not isinstance(agent, dict) for agent in agents):
            raise StartReadyRefused('orca_unavailable', 'Orca worktree agents are malformed.')
        for agent in agents:
            pane = agent.get('paneKey')
            if 'address' not in agent and 'hasLivePty' not in agent and isinstance(pane, str) and pane.strip():
                if not is_worker_title(agent.get('conversationName')):
                    asleep[pane] = path.name
                    for number in issues & registered:
                        reasons.setdefault(number, f'sleeping coordinator ({path.name})')
                continue
            handle = agent.get('address')
            attached = agent.get('hasLivePty')
            if type(attached) is not bool or (attached and not (isinstance(handle, str) and HANDLE.fullmatch(handle))):
                raise StartReadyRefused('orca_unavailable', 'An Orca worktree agent lacks its terminal binding.')
            if attached:
                live_paths[handle] = path.name

    if not (live_paths or asleep) or issues <= reasons.keys():
        return reasons
    if local_run_records or asleep:         # Orca's Run list does not name the pane, its records do.
        import contextlib
        import sqlite3
        from ce_core import _open_orca_db_ro

        try:
            with contextlib.closing(_open_orca_db_ro(env.resolved_orca_db())) as conn:
                for column, seats, word in (('coordinator_handle', live_paths, 'live'),
                                            ('coordinator_pane_key', asleep, 'sleeping')):
                    for key, path in seats.items():
                        for run in conn.execute(f'SELECT objective FROM runs WHERE {column} = ? AND legacy = 0', (key,)):
                            match = ISSUE_RUN_RE.match(run['objective'] or '')
                            if match and (number := int(match[1] or match[2])) in issues:
                                reasons.setdefault(number, f'{word} coordinator ({path})')
        except (OSError, sqlite3.Error) as exc:
            raise StartReadyRefused('orca_unavailable', 'Local Orca Run records are unavailable.') from exc
        if local_run_records or not live_paths:
            return reasons
    pagination: list[str] = []
    seen_cursors: set[str] = set()
    seen_runs: set[str] = set()
    for _ in range(RUN_LIST_MAX_PAGES):
        args = ['orca', 'orchestration', 'run-list', '--environment', 'local', '--full',
                '--limit', str(RUN_LIST_PAGE_LIMIT), *pagination, '--json']
        page = _parse_orca_envelope(*env.exec(args, timeout=15), code='orca_unavailable', label='orca run-list')
        if problem := c.orca_run_page_problem(page, RUN_LIST_PAGE_LIMIT):
            raise StartReadyRefused('orca_unavailable', problem)
        for run in page['runs']:
            run_id = run['id']
            holder = run['coordinator_handle']
            if (not pod_reads.RUN.fullmatch(run_id) or run_id in seen_runs
                    or (holder is not None and not HANDLE.fullmatch(holder)) or run['legacy'] not in (0, 1)):
                raise StartReadyRefused('orca_unavailable', 'Orca returned a malformed or repeated Run identity.')
            seen_runs.add(run_id)
            path = live_paths.get(holder)
            if path is None or run['legacy']:
                continue
            objective = run.get('objective')
            if not isinstance(objective, str) or not objective.strip():
                raise StartReadyRefused('orca_unavailable', 'An Orca coordinator Run lacks its objective.')
            match = ISSUE_RUN_RE.match(objective)
            if match and (number := int(match[1] or match[2])) in issues:
                reasons[number] = f'live coordinator ({path})'
        cursor = page['nextCursor']
        if cursor is None or issues <= reasons.keys():
            return reasons
        if cursor in seen_cursors:
            break
        seen_cursors.add(cursor)
        pagination = ['--cursor', cursor]
    raise StartReadyRefused('orca_unavailable', 'Orca Run inventory is incomplete.')


def _select_ready_issues_with_pod(
    env: StartReadyEnv,
    *, open_issues=None, pod_reply=None,
) -> tuple[dict[str, Any], list[pod_reads.Row], dict[int, list[str]]]:
    """Select eligible and excluded ready GitHub issues, returning Pod rows and issue map too."""
    if not isinstance(env.repo_slug, str) or not pod_reads.SLUG.fullmatch(env.repo_slug):
        raise StartReadyRefused(
            'invalid_repository',
            f'Repository {env.repo_slug!r} is not a valid GitHub owner/name slug.',
        )

    open_issues = _list_open_github_issues(env) if open_issues is None else open_issues
    load_tasks = _overlap_loader(env, open_issues)
    pod_rows, open_by_issue = _list_open_pod_objectives_and_issues(env, pod_reply=pod_reply)
    seated = _seated_issue_reasons(env, {
        issue['number'] for issue in open_issues
        if READY_LABEL in issue['labels'] and not hold_or_wait_labels(issue['labels'])
        and issue['number'] not in open_by_issue and not issue['blocker'] and issue['priority'] != 'unknown'
    })

    eligible: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    for issue in open_issues:
        label_set = set(issue['labels'])
        if READY_LABEL not in label_set:
            continue
        reasons: list[str] = []
        objectives = open_by_issue.get(issue['number'], [])
        hold_labels = hold_or_wait_labels(label_set)
        if hold_labels:
            reasons.extend(hold_labels)
        if issue['blocker']:
            reasons.append(issue['blocker'])
        if issue['priority'] == 'unknown':
            reasons.append('priority unavailable')
        if objectives:
            reasons.append(f'open Pod objective ({", ".join(objectives)})')
        if issue['number'] in seated:
            reasons.append(seated[issue['number']])
        if not reasons:
            try:
                _fresh_issue_tier(issue, env.project)
            except StartReadyRefused as exc:
                reasons.append(exc.message)
        if not reasons and (conflict := _start_overlap(env, issue, load_tasks=load_tasks)):
            reasons.append(conflict)
        if reasons:
            excluded.append({
                'number': issue['number'],
                'title': issue['title'],
                'url': issue['url'],
                'reasons': reasons,
                'reason': '; '.join(reasons),
                'objectives': list(objectives),
                'priority': issue['priority'],
                'position': None,
                'created_at': issue['created_at'],
            })
        else:
            eligible.append({
                'number': issue['number'],
                'title': issue['title'],
                'url': issue['url'],
                'priority': issue['priority'],
                'position': len(eligible) + 1,
                'created_at': issue['created_at'],
                'reason': 'waiting for slot',
            })

    return {
        'repository': env.repo_slug,
        'eligible': eligible,
        'excluded': excluded,
    }, pod_rows, open_by_issue


def select_ready_issues(*, env: StartReadyEnv | None = None) -> dict[str, Any]:
    """Select eligible and excluded ready GitHub issues using read-only GitHub, Pod and Orca reads.

    Raises `StartReadyRefused` when the repository is invalid or GitHub/Pod inputs are unavailable,
    truncated, malformed, or contain unreadable/mismatched open objective bindings.
    """
    env = env if env is not None else StartReadyEnv()
    selection, _, _ = _select_ready_issues_with_pod(env)
    return selection


def _unready_issues_with_completeness(env):
    from ce_orca_names import issue_display_name

    rows = _list_open_github_issues(env)
    _, open_by_issue = _list_open_pod_objectives_and_issues(env)
    relevant = [
        row for row in rows
        if row['number'] not in open_by_issue
        and READY_LABEL not in row['labels']
        and not hold_or_wait_labels(row['labels'])
        and 'parked' not in row['labels']
        and not row['title'].lstrip().upper().startswith('SEAL:')
    ]
    candidates = [
        row for row in relevant
        if isinstance(row.get('blockedBy'), dict) and row.get('blocker') is None
    ]
    incomplete_candidates = [
        row for row in relevant
        if not isinstance(row.get('blockedBy'), dict) or row.get('blocker') in _UNRESOLVED_BLOCKER_CODES
    ]
    inspect_nums = {row['number'] for row in candidates} | {row['number'] for row in incomplete_candidates}
    seated = _seated_issue_reasons(env, inspect_nums, local_run_records=True) if inspect_nums else {}
    incomplete = any(row['number'] not in seated for row in incomplete_candidates)
    items = [
        *({'number': row['number'], 'title': issue_display_name(row['number'], row['title'])}
          for row in candidates if row['number'] not in seated),
        *({'number': row['number'], 'title': issue_display_name(row['number'], row['title']),
           'blocker': row['blocker']} for row in rows
          if str(row.get('blocker', '')).startswith('closed blocker #')),
    ]
    return items, incomplete


def observe_ready_issue_numbers(
    *,
    env: StartReadyEnv | None = None,
    pod_command: Callable[..., list[str]] | None = None,
    timeout: float | None = None,
    unready_only: bool = False,
) -> dict[str, Any]:
    """Run read-only ready selection as the repository owner and return minimal JSON-safe issue numbers or refusal code.

    Intended for Watch's confined owner observation unit: preserves `ce_hermes_broker.pod_command`,
    the owner environment (`POD_STATE_HOME` / `XDG_STATE_HOME`), and a single bounded deadline across
    GitHub, Pod, and Pod objective-log reads. Refuses to run as root.
    """
    deadline: float | None = None
    if timeout is not None:
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout < 0.001:
            return {'ok': False, 'code': 'watch_read_budget_exhausted'}
        deadline = time.monotonic() + float(timeout)

    try:
        if env is None:
            if pod_command is None:
                import ce_hermes_broker as hb
                pod_cmd = hb.pod_command
            else:
                pod_cmd = pod_command

            def run_cmd(args: list[str], *, timeout: int = 30) -> tuple[int, str, str]:
                effective_timeout = float(timeout)
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining < 0.001:
                        return 124, '', 'watch_read_budget_exhausted'
                    effective_timeout = min(effective_timeout, remaining)
                if args[:3] in (['gh', 'issue', 'list'], ['gh', 'issue', 'view']):
                    cmd = list(args)
                elif args == ['pod', 'status', '--all', '--json']:
                    cmd = list(pod_cmd('status', '--all', '--json'))
                elif args[:3] in (['orca', 'worktree', 'ps'], ['orca', 'orchestration', 'run-list']):
                    from ce_admin_fam_pod import ORCA
                    cmd = [ORCA, *args[1:]]
                else:
                    return 126, '', 'unexpected_watch_ready_command'
                try:
                    proc = subprocess.run(
                        cmd,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        timeout=effective_timeout,
                        check=False,
                    )
                    return proc.returncode, proc.stdout, proc.stderr
                except subprocess.TimeoutExpired:
                    return 124, '', 'timeout'
                except OSError as exc:
                    return 127, '', f'{type(exc).__name__}: {exc}'

            env = StartReadyEnv(
                project=DEFAULT_PROJECT,
                repo_slug=f'{c.OWNER}/{DEFAULT_PROJECT}',
                run_cmd=run_cmd,
            )

        if env.effective_uid() == 0:
            raise StartReadyRefused('root_forbidden', 'omctl tasks start-ready runs as j3w1, never as root.')
        if unready_only:
            unready_items, incomplete = _unready_issues_with_completeness(env)
            result = {'ok': True, 'unready': unready_items, **({'incomplete': True} if incomplete else {})}
        else:
            selection = select_ready_issues(env=env)
            result = {'ok': True, 'issues': sorted(item['number'] for item in selection['eligible'])}
        if deadline is not None and time.monotonic() >= deadline:
            return {'ok': False, 'code': 'watch_read_budget_exhausted'}
        return result
    except StartReadyRefused as exc:
        if exc.detail.get('stderr') == 'watch_read_budget_exhausted':
            return {'ok': False, 'code': 'watch_read_budget_exhausted'}
        return {'ok': False, 'code': exc.code}
    except Exception:
        return {'ok': False, 'code': 'read_failed'}


def _read_working_counts(env, pod_rows, open_by_issue):
    """Count the working coordinators read-only, for the dry run and the waits view."""
    from ce_resume_stopped import read_watch_restart_records_readonly

    records = _read_state_records_readonly(env)
    restart_records = list(read_watch_restart_records_readonly(env).values())
    repo_key = pod_reads.key(env.repo_slug)
    has_repo_objectives = any(
        row.problem is None and (row.repository == env.repo_slug or pod_reads.key(row.repository) == repo_key)
        for row in pod_rows
    )
    has_unknown_restarts = any(r['state'] == 'unknown' for r in restart_records)
    need_terminals = (
        any(r['state'] in ('launched', 'unknown') for r in records)
        or has_repo_objectives
        or has_unknown_restarts
    )
    live_terminals = _list_live_local_terminals(env) if need_terminals else {}
    active_records = [
        rec for rec in records
        if _record_is_live(rec, live_terminals=live_terminals, open_by_issue=open_by_issue)
    ]
    return _watch_working_counts(env, active_records, pod_rows, open_by_issue,
                                 live_terminals if need_terminals else None, restart_records), active_records


def run_dry_run(*, env: StartReadyEnv | None = None) -> tuple[int, dict[str, Any]]:
    """Run the read-only dry-run start list for ready GitHub issues and coordinator counts."""
    env = env if env is not None else StartReadyEnv()
    attempt_box: list[AdmissionAttempt] = []
    try:
        if env.effective_uid() == 0:
            raise StartReadyRefused('root_forbidden', 'omctl tasks start-ready runs as j3w1, never as root.')
        selection, pod_rows, open_by_issue = _select_ready_issues_with_pod(env)
        counts, active_records = _read_working_counts(env, pod_rows, open_by_issue)
        active_issues = {rec['issue'] for rec in active_records}
        eligible = []
        for item in selection['eligible']:
            blocker = _fresh_worktree_blocker(item['number'], active_issues, env)
            if blocker:
                selection['excluded'].append({**item, 'position': None, 'reason': blocker,
                                              'reasons': [blocker], 'objectives': []})
            else:
                eligible.append({**item, 'position': len(eligible) + 1})
        selection['eligible'] = eligible
        return 0, {
            'ok': True,
            'dry_run': True,
            **selection,
            'working_coordinators': counts.working,
            'waiting_or_parked_coordinators': counts.waiting_or_parked,
            'resumable_coordinators': counts.resumable,
            'working_objectives': counts.working_objectives,
            'resumable_objectives': counts.resumable_objectives,
            'admission': _admission_status(env),
        }
    except StartReadyRefused as exc:
        return 3, {
            'ok': False,
            'refused': True,
            'code': exc.code,
            'repository': env.repo_slug,
            'message': exc.message,
            'detail': exc.detail,
        }


def run_waits(*, env: StartReadyEnv | None = None):
    """Read open objectives, the start gate's count of working ones and Watch's idle observation."""
    import ce_lead_asks as asks
    from ce_lead_mail import _binding, shown_at
    from ce_release_waits import waits_on_lead
    from ce_work.projection import read_published

    env = env or StartReadyEnv()
    try:
        rows, by_issue = _list_open_pod_objectives_and_issues(env)
        issues = {objective: number for number, objectives in by_issue.items() for objective in objectives}
        snapshot = read_published(now=env.current_time())
        work = ((snapshot.get('board') or {}).get('work') or []
                if snapshot and not snapshot.get('expired') else [])
        idle = {item['wait_objective']: item['wait_since'] for item in work
                if item.get('repo') == env.project and item.get('wait_objective')
                and pod_reads._bounded_epoch(item.get('wait_since'))}
        try:
            working, unread = _read_working_counts(env, rows, by_issue)[0].working_objectives, None
        except StartReadyRefused as exc:
            working, unread = (), f'unknown, {exc.code}'
        binding = _binding() if env.project == DEFAULT_PROJECT else None
        projected = asks.read(binding['run'], binding.get('director_run'), db=env.resolved_orca_db()) if binding else None
        shown = shown_at(binding['run']) if binding else {}
        lead_asks = asks.unanswered(projected or ())
        now = env.current_time()
        result = []
        for row in sorted(rows, key=lambda item: item.objective):
            if not pod_reads._in(row, env.repo_slug):
                continue
            source = _read_first_objective_entry(
                env.resolved_pod_objectives_dir(), pod_reads.key(env.repo_slug), row.objective,
                owner_uid=env.expected_owner_uid(),
            )['source']
            title = _clean_title(source.get('title') or source.get('text') or row.objective)
            since = idle.get(row.objective)
            on_lead = waits_on_lead(row.run, lead_asks)
            if on_lead or since is not None and any(wait.at > since for wait in row.waits or ()):
                since = None
            result.append({'objective': row.objective, 'issue': issues.get(row.objective), 'title': title,
                           'state': ('waiting on the lead' if on_lead else 'idle without reason' if since is not None else
                                     'waiting' if row.waits else unread or 'working' if unread or row.objective in working else
                                     ('open, no wait recorded' if row.run else 'open, Run unbound')),
                           'idle_since': since,
                           'waits': [{'type': wait.type, 'value': wait.value, 'since': wait.at}
                                     for wait in row.waits or ()] if row.waits is not None else None})
        return 0, {'ok': True, 'waits_view': True, 'repository': env.repo_slug,
                   'now': now, 'coordinators': result, 'lead_asks': lead_asks if projected is not None else None,
                   'lead_asks_text': asks.listing(lead_asks, now, shown, limit=None)
                   if lead_asks else None}
    except StartReadyRefused as exc:
        return 3, {'ok': False, 'refused': True, 'code': exc.code, 'message': exc.message}


def run_start_issue(issue_number: int, *, env: StartReadyEnv | None = None,
                    after: int | None = None) -> tuple[int, dict[str, Any]]:
    """Run lead-only guarded start for one explicit ready GitHub issue."""
    return _run_start_issue(issue_number, env if env is not None else StartReadyEnv(), after=after)


def reserve_watch_issue(issue_number: int, lead_run: str, *,
                        env: StartReadyEnv | None = None) -> tuple[int, dict[str, Any]]:
    """Reserve one issue in Watch's owner unit using the Run supplied by the monitor."""
    env = env if env is not None else StartReadyEnv(owner_uid=c.uidgid()[0], watch_reservation=True)
    return _run_start_issue(issue_number, env, reservation_lead=lead_run)


def prepare_watch_start(lead_run: str, *, env: StartReadyEnv | None = None, external_handoff_hops=None,
                        include_queue_state: bool = False, seen=(), skip=()):
    """Reserve and prepare at most one coordinator launch for the selected tier without submitting its goal.

    `unseen` in a refusal names the issue whose worktree path has a tab that Watch has not looked at (#1304): it looks,
    then calls again with those tabs in `seen`, or with the issue in `skip` when an old tab there stays open."""
    env = env if env is not None else StartReadyEnv(owner_uid=c.uidgid()[0], watch_reservation=True)
    return _run_start_issue(None, env, reservation_lead=lead_run, prepare=True,
                            external_handoff_hops=external_handoff_hops,
                            include_queue_state=include_queue_state, seen=seen, skip=skip)


def _classify_watch_non_start(env: StartReadyEnv, *, lead_run: str, counts: Any, pod_rows: list[pod_reads.Row],
                              eligible_count: int, restart_won: bool = False,
                              unresolved_reason: str | None = None, held_reason: str | None = None,
                              dir_fd: int | None = None, read_only: bool = True) -> dict[str, Any]:
    """Prove whether a Watch non-start pass is `empty`, `held`, `restart`, or `unavailable`."""
    import ce_coordinator_launch as launch
    import ce_quota_handoff as qh

    try:
        policy = _read_admission_policy(env)
    except StartReadyRefused as exc:
        return {
            'eligible': int(eligible_count), 'working': int(counts.working),
            'queue_state': _classify_refusal_non_start(exc.code), 'reason': exc.code,
        }
    base = {
        'eligible': int(eligible_count),
        'working': int(counts.working),
    }
    if not isinstance(lead_run, str) or not pod_reads.RUN.fullmatch(lead_run):
        return {**base, 'queue_state': 'unavailable', 'reason': 'lead_run_unknown'}
    if restart_won:
        return {**base, 'queue_state': 'restart', 'reason': 'restart_won'}
    try:
        pod_config = _read_pod_config(env)
        holds = qh.parse_pod_config_holds(pod_config, now=env.current_time())
        if not isinstance(holds, dict) or holds.get('ok') is not True:
            raise StartReadyRefused('pod_config_unreadable', 'Pod pause/drain holds could not be verified.')
        _check_pod_role_holds(pod_config)
        try:
            launch.select_coordinator_launch_route(
                tier='standard',
                pod_config_reader=lambda: pod_config,
                quota_reader=env.quota_reader,
                claude_reader=env.claude_reader,
                now=env.current_time(),
            )
        except launch.Refused as exc:
            raise StartReadyRefused(exc.code, exc.detail or exc.code) from None
        _check_pod_build_slots(pod_config, pod_rows, env=env)
        _check_memory(env, policy=policy)
        _check_pressure(env, dir_fd=dir_fd, policy=policy, read_only=read_only)
    except StartReadyRefused as exc:
        return {**base, 'queue_state': _classify_refusal_non_start(exc.code), 'reason': exc.code}
    if eligible_count > 0:
        return {**base, 'queue_state': 'held', 'reason': 'eligible_not_started'}
    if unresolved_reason is not None:
        return {**base, 'queue_state': 'unavailable', 'reason': unresolved_reason}
    if held_reason is not None:
        return {**base, 'queue_state': 'held', 'reason': held_reason}
    return {**base, 'queue_state': 'empty', 'reason': 'proved_empty'}


def _refused_watch_restarts(env: StartReadyEnv, state_dir_fd: int) -> set[str]:
    """Objectives whose own restart Watch refused in its last rounds, from the refusal journal (#1334)."""
    from ce_resume_stopped import PASSED_RESTART_REFUSALS

    try:
        rows = admission.journal_rows(state_dir_fd, env.expected_owner_uid())
    except (OSError, ValueError, TypeError, RecursionError):
        return set()                                    # unreadable: the start gives way as before
    now = env.current_time()
    return {row['candidate'] for row in rows
            if row.get('source') == 'watch_restart' and row.get('active') is True
            and row.get('reason') in PASSED_RESTART_REFUSALS and isinstance(row.get('candidate'), str)
            and type(row.get('last_at')) in (int, float) and 0 <= now - row['last_at'] <= 900}


def _watch_restart_offer(env: StartReadyEnv, state_dir_fd: int, live_terminals: dict[str, dict[str, Any]], *,
                         lead_run: str, external_handoff_hops=None,
                         held_out: list[str] | None = None, skip: set[str] | None = None):
    """Query the highest-priority Watch restart candidate using `env`'s shared boundaries."""
    from ce_resume_stopped import ResumeStoppedEnv, ResumeStoppedRefused, classify_objectives, watch_restart_candidate

    try:
        restart_env = ResumeStoppedEnv(
            project=env.project, repo_slug=env.repo_slug, pod_objectives_dir=env.pod_objectives_dir,
            run_cmd=env.exec, owner_uid=env.owner_uid, euid=env.euid, now=env.now,
        )
        cand_kwargs: dict[str, Any] = {'report_unproved': False, 'lead_run': lead_run}
        if external_handoff_hops is not None:
            cand_kwargs['external_handoff_hops'] = external_handoff_hops
        if held_out is not None:
            cand_kwargs['held_out'] = held_out
        if skip:
            classified = classify_objectives(env=restart_env, require_open_issue=True)
            classified['restartable'] = [row for row in classified['restartable'] if row['objective'] not in skip]
            cand_kwargs['classified'] = classified
        candidate, _ = watch_restart_candidate(restart_env, env, state_dir_fd, live_terminals, **cand_kwargs)
        return candidate
    except ResumeStoppedRefused as exc:
        raise StartReadyRefused(exc.code, exc.message, exc.detail) from None


def evaluate_watch_queue_state(lead_run: str, *, env: StartReadyEnv | None = None,
                               external_handoff_hops=None) -> dict[str, Any]:
    """Read-only post-restart evaluation proving whether Watch's queue is `empty`, `held`, `restart`, or `unavailable`."""
    from ce_resume_stopped import _read_watch_restart_records

    env = env if env is not None else StartReadyEnv(owner_uid=c.uidgid()[0], watch_reservation=True)
    attempt_box: list[AdmissionAttempt] = []
    try:
        if env.effective_uid() == 0:
            raise StartReadyRefused('root_forbidden', 'Watch queue evaluation runs as j3w1, never as root.')
        if not isinstance(lead_run, str) or not pod_reads.RUN.fullmatch(lead_run):
            raise StartReadyRefused('lead_run_unknown', 'Lead Run ID could not be verified.')
        open_issues = _list_open_github_issues(env)
        pod_rows, open_by_issue = _list_open_pod_objectives_and_issues(env)
        with _start_ready_lock(env) as state_dir_fd:
            records = _read_state_records(state_dir_fd, env=env)
            restart_records_map = _read_watch_restart_records(state_dir_fd, env=env)
            repo_key = pod_reads.key(env.repo_slug)
            has_repo_objectives = any(
                row.problem is None and (row.repository == env.repo_slug or pod_reads.key(row.repository) == repo_key)
                for row in pod_rows
            )
            has_unknown_restarts = any(r['state'] == 'unknown' for r in restart_records_map.values())
            need_terminals = (
                any(r['state'] in ('launched', 'unknown') for r in records)
                or has_repo_objectives or has_unknown_restarts
            )
            live_terminals = _list_live_local_terminals(env) if need_terminals else {}
            active_records = [
                rec for rec in records
                if _record_is_live(rec, live_terminals=live_terminals, open_by_issue=open_by_issue)
            ]
            counts = _watch_working_counts(
                env, active_records, pod_rows, open_by_issue,
                live_terminals if need_terminals else None, restart_records_map.values(),
            )
            dependencies = {record['issue']: record['code_dependency'] for record in records
                            if record.get('code_dependency')}
            issue_row, _, eligible_numbers, unresolved, held_prepared = _watch_start_offer_detail(
                open_issues, open_by_issue, active_records, live_terminals, env, lead_run,
                dependencies=dependencies,
            )
            eligible_count = len(eligible_numbers) if eligible_numbers else (1 if issue_row is not None else 0)
            unresolved_reason = unresolved[0][1] if unresolved else None
            held_reason = held_prepared[0][1] if held_prepared else None
            restart_held: list[str] = []
            restart_won = bool(pod_rows and _watch_restart_offer(
                env, state_dir_fd, live_terminals, lead_run=lead_run,
                external_handoff_hops=external_handoff_hops, held_out=restart_held,
            ) is not None)
            if not restart_won and held_reason is None and restart_held:
                held_reason = restart_held[0]
        info = _classify_watch_non_start(
            env, lead_run=lead_run, counts=counts, pod_rows=pod_rows,
            eligible_count=eligible_count, restart_won=restart_won,
            unresolved_reason=unresolved_reason, held_reason=held_reason,
            read_only=True,
        )
        return {'ok': True, **info}
    except StartReadyRefused as exc:
        return {
            'ok': True,
            'queue_state': _classify_refusal_non_start(exc.code),
            'reason': exc.code,
            'eligible': 0,
            'working': None,
        }


def watch_lead_worktree():
    from ce_roles_thin import placement

    return placement('lead', DEFAULT_PROJECT)['worktree']


def _add_watch_worktree(task, worktree, *, display_name=None, base=DEFAULT_BASE_BRANCH):
    import ce_orca_names as metadata
    import ce_worktree as wt

    parent_path = watch_lead_worktree()
    parent = metadata.validate_parent(DEFAULT_PROJECT, 'path:' + parent_path, expected_path=parent_path)
    wt.execute_checked(wt.plan('add', DEFAULT_PROJECT, task, base, branch_prefix='orca'))
    metadata.created(
        DEFAULT_PROJECT,
        worktree,
        parent=parent,
        name=display_name or metadata.task_display_name(task),
    )


def _fresh_issue_tier(issue, project, *, reserved=None):
    import ce_coordinator_launch as launch
    from ce_roles_thin import coordinator_issue_tier

    tier = coordinator_issue_tier(issue)
    if tier is None:
        raise StartReadyRefused('github_unreadable', 'Could not verify labels for the GitHub issue.')
    try:
        tier = launch.coordinator_issue_resume_tier(reserved, tier)
        launch._require_coordinator_complex_label(tier, issue.get('title'), issue.get('body'), project=project)
    except launch.Refused as exc:
        raise StartReadyRefused(exc.code, exc.detail or exc.code) from None
    return tier


def _fresh_worktree_blocker(number, active_issues, env):
    if number in active_issues:
        return 'start reserved'
    root = env.resolved_worktrees_root() / env.project
    if os.path.lexists(root / f'issue-{number}'):
        return 'existing task worktree'
    return None


def watch_start_blocker(row, open_by_issue, active_issues, env, *, repair=False, prepared=False):
    number = row['number']
    hold_labels = hold_or_wait_labels(row['labels'])
    if READY_LABEL not in row['labels'] or hold_labels:
        if hold_labels:
            return 'on hold' if any(lbl.casefold().startswith(HOLD_LABEL_PREFIX) for lbl in hold_labels) else hold_labels[0]
        return 'not ready'
    if row.get('blocker'):
        return row['blocker']
    if row.get('priority') == 'unknown' and not repair:
        return 'priority unavailable'
    if number in open_by_issue:
        return 'open Pod objective'
    if prepared:
        return None
    if blocker := _fresh_worktree_blocker(number, active_issues, env):
        return blocker
    try:
        _fresh_issue_tier(row, env.project)
    except StartReadyRefused as exc:
        return exc.message
    return None


def _overlap_loader(env, issues):
    from functools import cache
    from ce_work_overlap import open_task_paths

    @cache
    def load():
        return open_task_paths(c.HOME / 'dev' / env.project, env.resolved_worktrees_root() / env.project,
                               issue_bodies={issue['number']: issue.get('body') for issue in issues})

    return load


class _OverlapCheckUnavailable(ValueError):
    """Raised when live task-path overlap evidence cannot be read from Git."""

    def __init__(self, message: str, *, code: str = 'overlap_check_unavailable'):
        super().__init__(message)
        self.code = code


def _start_overlap(env, row, *, load_tasks, after=None, own_worktree=None, raise_unavailable=False):
    import ce_work_overlap as overlap

    if env.project != overlap.PROJECT:
        return None
    try:
        paths = overlap.declared_paths(row.get('body'))
    except ValueError as exc:
        return str(exc)
    if not paths:
        return None
    try:
        loaded = load_tasks()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        if raise_unavailable:
            raise _OverlapCheckUnavailable(str(exc), code='overlap_check_unavailable') from None
        return str(exc)
    parent = env.resolved_worktrees_root() / env.project
    tasks = (task for task in loaded if parent / task.task != own_worktree)
    return overlap.start_conflict(paths, tasks, sequenced_after=after)


class _DependencyCheckUnavailable(ValueError):
    """Raised when a recorded --after reviewed-dependency check could not be read/verified."""

    def __init__(self, message: str, *, code: str = 'reviewed_dependency_unavailable'):
        super().__init__(message)
        self.code = code


def _reviewed_dependency(env, number):
    from ce_work_overlap import reviewed_dependency

    try:
        return reviewed_dependency(number, env=env)
    except (OSError, ValueError) as exc:
        raise _DependencyCheckUnavailable(str(exc)) from None


def _reviewed_start_base(env, pin, issues):
    if pin is None:
        return DEFAULT_BASE_BRANCH
    predecessor = pin['issue']
    if not any(row['number'] == predecessor for row in issues):
        raise ValueError(f'Code dependency #{predecessor} is no longer open.')
    if _reviewed_dependency(env, predecessor) != pin:
        raise ValueError(f'The exact reviewed head for #{predecessor} changed. Record the sequence again.')
    return pin['head']


def _watch_unresolved_reason(row, open_by_issue, active_issues, env, *, prepared=False):
    """Return a queue-proof unavailability code when an otherwise-unblocked ready issue lacks priority or dep proof."""
    number = row['number']
    root = env.resolved_worktrees_root() / env.project
    if READY_LABEL not in row['labels'] or hold_or_wait_labels(row['labels']):
        return None
    if number in open_by_issue or number in active_issues or (not prepared and os.path.lexists(root / f'issue-{number}')):
        return None
    blocker = row.get('blocker')
    if blocker in _UNRESOLVED_BLOCKER_CODES:
        return _UNRESOLVED_BLOCKER_CODES[blocker]
    if not blocker and row.get('priority') == 'unknown':
        return 'priority_unavailable'
    return None


def _watch_candidate_analysis(issues, open_by_issue, active_records, env, dependencies=None):
    """Return `(eligible_rows, unresolved)` separating genuinely eligible candidates from missing-proof ones."""
    active = {record['issue'] for record in active_records}
    tasks = _overlap_loader(env, issues)
    raw_eligible = [row for row in issues if watch_start_blocker(row, open_by_issue, active, env) is None]
    raw_unresolved = [
        (row, reason)
        for row in issues
        if (reason := _watch_unresolved_reason(row, open_by_issue, active, env)) is not None
    ]
    inspect_numbers = {row['number'] for row in raw_eligible} | {row['number'] for row, _ in raw_unresolved}
    seated = _seated_issue_reasons(env, inspect_numbers) if inspect_numbers else {}
    unresolved = [(row['number'], reason) for row, reason in raw_unresolved if row['number'] not in seated]
    eligible_rows = []
    for row in raw_eligible:
        if row['number'] in seated:
            continue
        pin = (dependencies or {}).get(row['number'])
        try:
            _reviewed_start_base(env, pin, issues)
        except _DependencyCheckUnavailable as exc:
            unresolved.append((row['number'], exc.code))
            continue
        except ValueError:
            continue
        try:
            conflict = _start_overlap(env, row, load_tasks=tasks, after=pin['issue'] if pin else None,
                                      raise_unavailable=True)
        except _OverlapCheckUnavailable as exc:
            unresolved.append((row['number'], exc.code))
            continue
        if conflict is None:
            eligible_rows.append(row)
    return eligible_rows, unresolved


def _watch_candidate(issues, open_by_issue, active_records, env, dependencies=None):
    eligible_rows, _ = _watch_candidate_analysis(issues, open_by_issue, active_records, env, dependencies)
    return eligible_rows[0] if eligible_rows else None


def _watch_start_offer_detail(issues, open_by_issue, active_records, live_terminals, env, lead_run, *,
                              dependencies=None, skip=()):
    """Rank eligible starts in both Watch paths and return `(chosen, pending, eligible_numbers, unresolved, held_prepared)`.

    `skip` names jobs that no new start may choose. `issues` stays whole: the overlap and dependency checks read them too."""
    fresh_rows, unresolved = _watch_candidate_analysis(issues, open_by_issue, active_records, env, dependencies)
    fresh_rows = [row for row in fresh_rows if f"issue-{row['number']}" not in skip]
    chosen = fresh_rows[0] if fresh_rows else None
    eligible_numbers = {row['number'] for row in fresh_rows}
    held_prepared: list[tuple[int, str]] = []
    pending = None
    tasks = _overlap_loader(env, issues)
    config = None
    prepared = {record['issue']: record for record in active_records if _prepared_watch_pane(record, env, lead_run)}
    for item in issues:
        number = item['number']
        record = prepared.get(number)
        if record is None:
            continue
        if not _prepared_pane_live(record, live_terminals):
            continue
        path = pathlib.Path(record['worktree'])
        if number in _seated_issue_reasons(env, {number}, live_terminals=live_terminals,
                                          own_worktree=path):
            continue
        if watch_start_blocker(item, open_by_issue, (), env, prepared=True):
            if (unres := _watch_unresolved_reason(item, open_by_issue, (), env, prepared=True)) is not None:
                unresolved.append((number, unres))
            continue
        pin = (dependencies or {}).get(number)
        try:
            _reviewed_start_base(env, pin, issues)
            if pin:
                from ce_work_overlap import _git

                try:
                    head = _git(path, 'rev-parse', 'HEAD').strip()
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    raise _DependencyCheckUnavailable(
                        f'Could not verify prepared worktree HEAD for #{number}: {exc}',
                        code='dependency_worktree_unavailable',
                    ) from None
                if head != pin['head']:
                    continue
        except _DependencyCheckUnavailable as exc:
            unresolved.append((number, exc.code))
            continue
        except ValueError:
            continue
        try:
            conflict = _start_overlap(env, item, load_tasks=tasks, after=pin['issue'] if pin else None,
                                      own_worktree=path, raise_unavailable=True)
        except _OverlapCheckUnavailable as exc:
            unresolved.append((number, exc.code))
            continue
        if conflict is not None:
            continue
        if config is None:
            config = _read_pod_config(env)
        try:
            _fresh_issue_tier(item, env.project, reserved=record.get('tier', 'standard'))
            _check_prepared_route(env, record['route'], config)
        except StartReadyRefused as exc:
            if _classify_refusal_non_start(exc.code) == 'held':
                held_prepared.append((number, exc.code))
            else:
                unresolved.append((number, exc.code))
            continue
        eligible_numbers.add(number)
        if chosen is None or priority.key(item) < priority.key(chosen):
            chosen, pending = item, record
    return chosen, pending, eligible_numbers, unresolved, held_prepared


def _watch_start_offer(issues, open_by_issue, active_records, live_terminals, env, lead_run, *,
                       dependencies=None, skip=()):
    """Rank eligible starts in both Watch paths."""
    chosen, pending, _, _, _ = _watch_start_offer_detail(
        issues, open_by_issue, active_records, live_terminals, env, lead_run,
        dependencies=dependencies, skip=skip,
    )
    return chosen, pending


def watch_receipt_digest(receipt):
    return hashlib.sha256(json.dumps(receipt, sort_keys=True).encode()).hexdigest()


def _prepared_watch_pane(record, env, lead_run, *, allow_approved_restart=False):
    import ce_coordinator_launch as launch

    if not (record.get('source') == 'watch' and record.get('state') == 'unknown'
            and record.get('prepared') is True and not record.get('prompt_attempted')
            and record.get('lead_run') == lead_run and record.get('boot_id') == env.current_boot_id()
            and launch.valid_coordinator_binding(record.get('terminal'))):
        return False
    route = record.get('route')
    if _is_permanent_coordinator_route(route, recorded_tier=record.get('tier')):
        return True
    if not allow_approved_restart or not launch.valid_coordinator_route(route):
        return False
    expected_reserved = record.get('reserved_tier')
    raw_wt = record.get('worktree')
    if expected_reserved not in ('standard', 'complex') or not isinstance(raw_wt, str) or not raw_wt.startswith('/'):
        return False
    wt = pathlib.Path(raw_wt)
    if wt.parent != env.resolved_worktrees_root() / env.project or not wt.name or wt.name in ('.', '..'):
        return False
    handle = record['terminal']['handle']
    stored = launch._stored_coordinator_receipt_route(wt, handle)
    if stored is None:
        stored = launch._latest_stored_coordinator_receipt_route(wt)
    return (
        stored is not None
        and dict(stored) == dict(route)
        and launch._route_approved_out_of_chain(stored)
        and launch._route_reserved_tier(stored) == expected_reserved
    )


def _prepared_pane_live(record, live_terminals):
    from ce_coordinator_launch import Refused, coordinator_terminal_binding

    binding = record['terminal']
    try:
        return coordinator_terminal_binding(live_terminals.get(binding['handle'])) == binding
    except Refused:
        return False


def _check_prepared_route(env, route, config, *, reserved_tier=None):
    import ce_coordinator_launch as launch
    import ce_quota_handoff as qh
    from ce_orca_names import short_model
    from ce_roles_thin import coordinator_route_tier

    now = env.current_time()
    holds = qh.parse_pod_config_holds(config, now=now)
    if not holds.get('ok'):
        raise StartReadyRefused('pod_config_unreadable', 'Pod pause and drain holds could not be verified.')
    _check_pod_role_holds(config)
    held = set(holds['paused_agents']) | set(holds['soft_drained_agents'])
    if held.intersection(qh._coordinator_hold_targets(route)):
        raise StartReadyRefused('prepared_route_held', 'The prepared coordinator route is paused or draining.')
    route_tier = coordinator_route_tier(route)
    if route_tier is None or (reserved_tier in ('standard', 'complex') and route_tier != reserved_tier):
        parsed_routes = pod_reads.routes(config)
        if parsed_routes is None or not parsed_routes.has(route['agent'], route['model'], route['effort']):
            raise StartReadyRefused('prepared_route_held', 'The prepared coordinator route is disabled in Pod config.')
    if route['agent'] != 'claude' and not (
            route_tier is None and route['agent'] == 'codex'
            and coordinator_route_tier(route, recorded=True) == 'complex'):
        return
    quota = launch._read_coordinator_quota(quota_reader=env.quota_reader, now=now)
    claude_reading = None
    if route['agent'] == 'claude':
        if callable(env.claude_reader):
            claude_reading = env.claude_reader()
        elif qh._claude_weekly_from_sources(None, quota, now).get('stage') == 'unknown':
            claude_reading = launch._read_coordinator_claude_usage()
    step = qh.assess_coordinator_step(route, holds=holds, quota_snapshot=quota, claude_reading=claude_reading, now=now)
    if not step['eligible']:
        reasons = ', '.join(step['reasons'])
        step_name = f"{short_model(route['model']).title()} {route['effort']}"
        raise StartReadyRefused('prepared_route_held', f'Prepared {step_name} is held ({reasons}).')


def _watch_working_counts(env, active_records, pod_rows, open_by_issue, live_terminals, restart_records):
    return _count_working_coordinators(active_records, pod_rows, open_by_issue, env.repo_slug,
                                       live_terminals=live_terminals, restart_records=restart_records,
                                       seated=_seated_objectives(env, pod_rows, live_terminals or {}))


def _recheck_reserved_capacity(env, record, pod_rows, *, dir_fd=None):
    policy = _read_admission_policy(env)
    config = _read_pod_config(env)
    _check_prepared_route(env, record['route'], config)
    _check_pod_build_slots(config, pod_rows, env=env)
    _check_memory(env, policy=policy)
    _check_pressure(env, dir_fd=dir_fd, policy=policy)


def record_watch_start_failure(issue, lead_run, code, *, env=None):
    """Finalize one Watch start-ready sweep pass as never-started after a host receipt or context failure before submit."""
    env = env if env is not None else StartReadyEnv(owner_uid=c.uidgid()[0], watch_reservation=True)
    fail = {'ok': False, 'code': 'watch_launch_unconfirmed'}
    if (env.effective_uid() == 0 or env.effective_uid() != env.expected_owner_uid()
            or type(issue) is not int or not 1 <= issue <= 9_999_999
            or not isinstance(lead_run, str) or not pod_reads.RUN.fullmatch(lead_run)):
        return fail
    safe_code = (
        code if isinstance(code, str) and re.fullmatch(r'[a-z0-9_]{1,48}', code)
        else 'watch_launch_unconfirmed'
    )
    try:
        with _admission_attempt(env, 'watch_start', issue, record_only=True) as (_fd, attempt):
            attempt.eligible = {issue}
            attempt.proved_slots = True
            attempt.pass_state = _classify_refusal_non_start(safe_code)
            attempt.non_start_reason = safe_code
        if attempt.weekly_error is not None:
            return {
                'ok': False,
                'code': 'weekly_counters_write_failed',
                'issue': issue,
                'weekly_recorded': False,
                'weekly_error': attempt.weekly_error,
            }
        return {'ok': True, 'issue': issue, 'recorded': safe_code}
    except (OSError, ValueError, TypeError, KeyError, StartReadyRefused):
        return fail


def record_watch_empty_episode(opened_at, closed_at, reason='proved_empty', *, env=None):
    """Journal one closed proved-empty Watch episode duration into `#1058`'s bounded refusal journal (idempotent)."""
    env = env if env is not None else StartReadyEnv(owner_uid=c.uidgid()[0], watch_reservation=True)
    if (env.effective_uid() == 0 or env.effective_uid() != env.expected_owner_uid()
            or type(opened_at) not in (int, float) or type(closed_at) not in (int, float)
            or not math.isfinite(opened_at) or not math.isfinite(closed_at)
            or opened_at < 0 or closed_at < opened_at):
        return {'ok': False, 'code': 'invalid_empty_episode'}
    try:
        with _start_ready_lock(env) as dir_fd:
            rows = admission.journal_rows(dir_fd, env.expected_owner_uid())
            if not any(
                isinstance(row, dict)
                and row.get('source') == 'watch_empty'
                and row.get('first_at') == float(opened_at)
                and row.get('last_at') == float(closed_at)
                for row in rows
            ):
                updated = admission.record_empty_episode_journal(
                    rows, opened_at=float(opened_at), closed_at=float(closed_at),
                    policy=_POLICY, reason=str(reason or 'proved_empty'),
                )
                _write_state_json(dir_fd, admission.JOURNAL, updated)
        return {'ok': True, 'recorded': True}
    except (OSError, ValueError, TypeError, KeyError, StartReadyRefused) as exc:
        return {'ok': False, 'code': 'empty_episode_journal_failed', 'error': type(exc).__name__}


def submit_watch_start(issue, lead_run, binding, receipt_digest, *, env=None, native=None):
    """Submit the goal once after Watch's host-side proof of the prepared pane."""
    import ce_agents
    import ce_coordinator_launch as launch
    from ce_orca_names import ORCA_SNAPSHOT_LIMIT
    from ce_roles_thin import RecordError, coordinator_route_tier, read_status_file

    env = env if env is not None else StartReadyEnv(owner_uid=c.uidgid()[0], watch_reservation=True)
    fail = {'ok': False, 'code': 'watch_launch_unconfirmed'}
    if (env.effective_uid() == 0 or env.effective_uid() != env.expected_owner_uid()
            or type(issue) is not int or not 1 <= issue <= 9_999_999
            or not isinstance(lead_run, str) or not pod_reads.RUN.fullmatch(lead_run)
            or not launch.valid_coordinator_binding(binding)):
        return fail
    path = env.resolved_worktrees_root() / DEFAULT_PROJECT / f'issue-{issue}'
    handle = binding['handle']
    attempt_box: list[AdmissionAttempt] = []
    res: dict[str, Any] = fail
    try:
        with _admission_attempt(env, 'watch_start', issue, count_pass=True) as (fd, attempt):
            attempt_box.append(attempt)
            attempt.eligible = {issue}
            attempt.proved_slots = True
            attempt.non_start_reason = 'watch_launch_unconfirmed'
            record = next((row for row in _read_state_records(fd, env=env) if row['issue'] == issue), {})
            route = record.get('route')
            recorded_tier = record.get('tier', 'standard')
            if (record.get('source') != 'watch' or record.get('state') != 'unknown'
                    or record.get('prompt_attempted') or record.get('lead_run') != lead_run
                    or record.get('boot_id') != env.current_boot_id()
                    or record.get('terminal') != binding or binding['worktreePath'] != str(path)
                    or record.get('worktree') != str(path)
                    or coordinator_route_tier(route, recorded=True) != recorded_tier):
                attempt.response = dict(fail)
                return attempt.response
            terminal = launch._local_call(native, 'terminal', 'show', '--terminal', handle, timeout=5).get('terminal')
            receipt = read_status_file(launch.coordinator_status_path(path, handle))
            if (launch.coordinator_terminal_binding(terminal) != binding
                    or ce_agents.normalize(terminal.get('agentIdentity')) != route['agent']
                    or ('tier' in record and (receipt.get('tier') != record['tier'] or receipt.get('route') != route))
                    or watch_receipt_digest(receipt) != receipt_digest):
                attempt.response = dict(fail)
                return attempt.response
            inventory = launch._local_call(native, 'worktree', 'ps', '--limit', str(ORCA_SNAPSHOT_LIMIT), timeout=5)
            tree, placement = launch.analyst_workspace(terminal, inventory, watch_lead_worktree())
            if tree is None or tree.get('unverifiableTerminalCount') not in (None, 0) or receipt.get('placement') != placement:
                attempt.response = dict(fail)
                return attempt.response
            _check_prepared_route(env, route, _read_pod_config(env))
            _check_memory(env)
            _check_pressure(env, dir_fd=fd)
            if pin := record.get('code_dependency'):
                pin_issues = _list_open_github_issues(env)
                if _reviewed_start_base(env, pin, pin_issues) != pin['head']:
                    attempt.response = dict(fail)
                    return attempt.response
            issues = _list_open_github_issues(env)
            row = next((item for item in issues if item['number'] == issue), None)
            if row is None or row.get('blocker') or hold_or_wait_labels(row['labels']) or READY_LABEL not in row['labels']:
                attempt.response = dict(fail)
                return attempt.response
            if pin := record.get('code_dependency'):
                from ce_work_overlap import _git

                if _git(path, 'rev-parse', 'HEAD').strip() != pin['head']:
                    attempt.response = dict(fail)
                    return attempt.response
            _fresh_issue_tier(row, env.project, reserved=recorded_tier)
            record.update(prompt_attempted=True, detail='Watch prompt submission is unconfirmed.')
            _write_state_record(fd, issue, record)
            prompt = launch._coordinator_start_prompt(
                issue, route, lead_run=lead_run, target=DEFAULT_TARGET, skips=record.get('route_skips', ()),
            )
            prompt_ok, prompt_err = launch._send_coordinator_prompt(
                handle, prompt, agent=route['agent'], native=native, terminal_raw=terminal,
            )
            if not prompt_ok:
                if prompt_err in launch.COORDINATOR_PROMPT_DISTINCT_CODES:
                    attempt.non_start_reason = prompt_err
                    attempt.response = {'ok': False, 'code': prompt_err}
                    return attempt.response
                attempt.response = dict(fail)
                return attempt.response
            record.update(state='launched', confirmed=True, prompt_sent=True)
            record.pop('detail', None)
            _write_state_record(fd, issue, record)
            attempt.admitted = True
            attempt.response = {'ok': True, 'issue': issue, 'state': 'started'}
            return attempt.response
    except StartReadyRefused as exc:
        res = {'ok': False, 'code': exc.code, 'detail': exc.detail} if exc.code in PREPARED_REFUSALS else dict(fail)
    except (OSError, ValueError, TypeError, KeyError, RecordError,
            launch.Refused, subprocess.SubprocessError):
        res = dict(fail)
    if attempt_box and attempt_box[0].weekly_error is not None:
        res['weekly_recorded'] = False
        res['weekly_error'] = attempt_box[0].weekly_error
    return res


def _run_start_issue(issue_number: int, env: StartReadyEnv, *,
                     reservation_lead=_CALLING_SEAT, prepare=False,
                     after: int | None = None, external_handoff_hops=None,
                     include_queue_state: bool = False, seen=(), skip=()) -> tuple[int, dict[str, Any]]:
    import ce_coordinator_launch as launch
    import ce_quota_handoff as qh

    attempt_box: list[AdmissionAttempt] = []
    try:
        if env.effective_uid() == 0:
            raise StartReadyRefused('root_forbidden', 'omctl tasks start-ready runs as j3w1, never as root.')
        if not isinstance(env.repo_slug, str) or not pod_reads.SLUG.fullmatch(env.repo_slug):
            raise StartReadyRefused(
                'invalid_repository',
                f'Repository {env.repo_slug!r} is not a valid GitHub owner/name slug.',
            )
        if not prepare and (type(issue_number) is not int or not (1 <= issue_number <= 9_999_999)):
            raise StartReadyRefused('invalid_issue', f'Invalid GitHub issue number: {issue_number!r}.')

        reserve_only = reservation_lead is not _CALLING_SEAT
        if reserve_only:
            if env.effective_uid() != env.expected_owner_uid():
                raise StartReadyRefused('owner_required', 'Watch must reserve the issue as the repository owner.')
            if not isinstance(reservation_lead, str) or not pod_reads.RUN.fullmatch(reservation_lead):
                raise StartReadyRefused('lead_run_unknown', 'Watch could not verify the protected lead Run.')
            lead_run = reservation_lead
        else:
            lead_run = _verify_dev_os_lead(env)

        source = 'watch_start' if reserve_only else 'manual_start'
        with _admission_attempt(env, source, issue_number if not prepare else None) as (state_dir_fd, attempt):
            attempt_box.append(attempt)
            open_issues = _list_open_github_issues(env)
            issue_row = next((row for row in open_issues if row['number'] == issue_number), None)
            if not prepare and issue_row is None:
                raise StartReadyRefused(
                    'issue_not_open',
                    f'GitHub issue #{issue_number} is not an open issue in {env.repo_slug}.',
                    {'issue': issue_number},
                )
            label_set = set(issue_row['labels']) if issue_row is not None else set()
            if not prepare and READY_LABEL not in label_set and after is None:
                raise StartReadyRefused(
                    'issue_not_ready',
                    f'GitHub issue #{issue_number} is missing the required {READY_LABEL!r} label.',
                    {'issue': issue_number},
                )
            hold_labels = hold_or_wait_labels(label_set)
            if not prepare and hold_labels:
                hold_label = HOLD_LABEL if HOLD_LABEL in hold_labels else hold_labels[0]
                raise StartReadyRefused(
                    'issue_held',
                    f'GitHub issue #{issue_number} is held ({hold_label}).',
                    {'issue': issue_number, 'hold': hold_label},
                )
            pod_rows, open_by_issue = _list_open_pod_objectives_and_issues(env)
            existing_objectives = open_by_issue.get(issue_number, [])
            if existing_objectives:
                raise StartReadyRefused(
                    'issue_has_open_objective',
                    f'GitHub issue #{issue_number} already has an open Pod objective ({", ".join(existing_objectives)}).',
                    {'issue': issue_number, 'objectives': list(existing_objectives)},
                )

            records = _read_state_records(state_dir_fd, env=env)
            from ce_resume_stopped import (
                _read_watch_restart_records, _settle_lost_watch_restarts, _settle_obsolete_watch_restarts,
            )

            restart_records_map = _read_watch_restart_records(state_dir_fd, env=env)
            repo_key = pod_reads.key(env.repo_slug)
            has_repo_objectives = any(
                row.problem is None and (row.repository == env.repo_slug or pod_reads.key(row.repository) == repo_key)
                for row in pod_rows
            )
            has_unknown_restarts = any(r['state'] == 'unknown' for r in restart_records_map.values())
            need_terminals = (
                any(r['state'] in ('launched', 'unknown') for r in records)
                or has_repo_objectives or has_unknown_restarts
            )
            live_terminals = _list_live_local_terminals(env) if need_terminals else {}
            if has_unknown_restarts:
                _settle_obsolete_watch_restarts(
                    state_dir_fd, restart_records_map, pod_rows, live_terminals,
                    sr_env=env, live_terminals_loaded=need_terminals,
                )
            lost = _lost_starts([*records, *restart_records_map.values()], env)
            _settle_lost_watch_restarts(state_dir_fd, restart_records_map, lost)
            restart_records = restart_records_map.values()
            open_issue_numbers = {row['number'] for row in open_issues}
            active_records: list[dict[str, Any]] = []
            settled_records: list[dict[str, Any]] = []
            for rec in records:
                no_tab = any(rec is row for row in lost)
                if rec['state'] == 'unknown' or no_tab:
                    settlement = _settle_unknown_record(
                        rec,
                        live_terminals=live_terminals,
                        open_by_issue=open_by_issue,
                        open_issue_numbers=open_issue_numbers,
                        env=env,
                        no_tab=no_tab,
                    )
                    if settlement is not None:
                        new_state, reason, detail_msg = settlement
                        rec['settled_from'] = rec['state']
                        rec['state'] = new_state
                        rec['settled_reason'] = reason
                        rec['settled_at'] = env.current_time()
                        rec['detail'] = detail_msg
                        if new_state == 'launched':
                            rec['confirmed'] = True
                        _write_state_record(state_dir_fd, rec['issue'], rec)
                        settled_records.append({
                            'issue': rec['issue'],
                            'state': new_state,
                            'reason': reason,
                        })
                if _record_is_live(rec, live_terminals=live_terminals, open_by_issue=open_by_issue):
                    active_records.append(rec)
                    if rec['issue'] == issue_number:
                        raise StartReadyRefused(
                            'duplicate_issue_start',
                            (
                                f'GitHub issue #{issue_number} already has an active or unconfirmed '
                                f'start-ready record (state={rec["state"]}).'
                            ),
                            {
                                'issue': issue_number,
                                'state': rec['state'],
                                'terminal_handle': rec.get('terminal_handle'),
                                'worktree': rec.get('worktree'),
                            },
                        )

            counts = _watch_working_counts(
                env, active_records, pod_rows, open_by_issue,
                live_terminals if need_terminals else None, restart_records,
            )
            policy = _read_admission_policy(env)
            attempt.proved_slots = True
            pending = None
            if prepare:
                dependencies = {record['issue']: record['code_dependency'] for record in records
                                if record.get('code_dependency')}
                issue_row, pending, filtered_eligible, unresolved, held_prepared = _watch_start_offer_detail(
                    open_issues, open_by_issue, active_records, live_terminals, env, lead_run,
                    dependencies=dependencies, skip=skip,
                )
                attempt.eligible = set(filtered_eligible)
                attempt.journal_eligible = (
                    set(filtered_eligible)
                    | {num for num, _ in unresolved}
                    | {num for num, _ in held_prepared}
                )
                unresolved_reason = unresolved[0][1] if unresolved else None
                held_reason = held_prepared[0][1] if held_prepared else None
                if issue_row is None:
                    if not include_queue_state:
                        if unresolved_reason is not None:
                            attempt.pass_state = 'unavailable'
                            attempt.non_start_reason = unresolved_reason
                        elif held_reason is not None:
                            attempt.pass_state = 'held'
                            attempt.non_start_reason = held_reason
                        attempt.response = {'ok': True, 'state': 'none'}
                        return 0, attempt.response
                    restart_held: list[str] = []
                    restart_won = bool(pod_rows and _watch_restart_offer(
                        env, state_dir_fd, live_terminals, lead_run=lead_run,
                        external_handoff_hops=external_handoff_hops,
                        held_out=restart_held, skip=set(skip),
                    ) is not None)
                    if not restart_won and held_reason is None and restart_held:
                        held_reason = restart_held[0]
                    info = _classify_watch_non_start(
                        env, lead_run=lead_run, counts=counts, pod_rows=pod_rows,
                        eligible_count=0, restart_won=restart_won,
                        unresolved_reason=unresolved_reason, held_reason=held_reason,
                        dir_fd=state_dir_fd, read_only=True,
                    )
                    attempt.pass_state = info['queue_state']
                    attempt.non_start_reason = info['reason']
                    attempt.response = {'ok': True, 'state': 'none', **info}
                    return 0, attempt.response
                issue_number = issue_row['number']
                attempt.candidate = issue_number
            pin = next((record.get('code_dependency') for record in records if record['issue'] == issue_number), None)
            if after is not None:
                try:
                    if after == issue_number or not any(row['number'] == after for row in open_issues):
                        raise ValueError(f'A distinct open issue is required for the code dependency #{after}.')
                    pin = _reviewed_dependency(env, after)
                except ValueError as exc:
                    raise StartReadyRefused('issue_sequence', str(exc)) from None
                _write_state_record(state_dir_fd, issue_number, {
                    'schema': RECORD_SCHEMA, 'project': env.project, 'issue': issue_number,
                    'state': 'sequenced', 'code_dependency': pin,
                    'worktree': str(env.resolved_worktrees_root() / env.project / f'issue-{issue_number}'),
                })
                if READY_LABEL not in label_set:
                    return 0, {'ok': True, 'state': 'sequenced', 'issue': issue_number,
                               'dependency': after, 'head': pin['head']}
            if issue_row.get('blocker') or issue_row.get('priority') == 'unknown':
                reason = issue_row.get('blocker') or 'priority unavailable'
                raise StartReadyRefused('issue_blocked', f'GitHub issue #{issue_number}: {reason}.')
            try:
                base = _reviewed_start_base(env, pin, open_issues)
            except ValueError as exc:
                raise StartReadyRefused('issue_sequence', str(exc)) from None
            if conflict := _start_overlap(env, issue_row, after=pin['issue'] if pin else None,
                                          load_tasks=_overlap_loader(env, open_issues),
                                          own_worktree=pathlib.Path(pending['worktree']) if pending else None):
                raise StartReadyRefused('issue_overlap', f'GitHub issue #{issue_number}: {conflict}.')

            if prepare and pod_rows:
                candidate = _watch_restart_offer(
                    env, state_dir_fd, live_terminals, lead_run=lead_run,
                    external_handoff_hops=external_handoff_hops,
                    skip={*_refused_watch_restarts(env, state_dir_fd), *skip},  # a start gives way only to a restart that can happen
                )
                if candidate and priority.rank(candidate['priority']) <= priority.rank(issue_row['priority']):
                    attempt.pass_state = 'restart'
                    attempt.non_start_reason = 'restart_won'
                    if not include_queue_state:
                        attempt.response = {'ok': True, 'state': 'none'}
                        return 0, attempt.response
                    attempt.response = {
                        'ok': True,
                        'state': 'none',
                        'queue_state': 'restart',
                        'reason': 'restart_won',
                        'eligible': len(attempt.eligible or ()),
                        'working': int(counts.working),
                    }
                    return 0, attempt.response
            if pending is not None:
                _recheck_reserved_capacity(env, pending, pod_rows, dir_fd=state_dir_fd)
                attempt.admitted = True
                attempt.defer_weekly = True
                return 0, {'ok': True, 'state': 'prepared', 'issue': issue_number,
                           'terminal': pending['terminal'], 'route': pending['route'],
                           **({'recorded_tier': pending['tier']}
                              if not _is_permanent_coordinator_route(pending['route']) else {})}
            pod_config = _read_pod_config(env)
            holds = qh.parse_pod_config_holds(pod_config, now=env.current_time())
            if not isinstance(holds, dict) or holds.get('ok') is not True:
                raise StartReadyRefused(
                    'pod_config_unreadable',
                    'Pod pause/drain holds could not be verified from pod config --json.',
                    {'code': holds.get('code') if isinstance(holds, dict) else 'invalid'},
                )
            tier = _fresh_issue_tier(issue_row, env.project)
            try:
                route_selection = launch.select_coordinator_launch_route(
                    tier=tier,
                    pod_config_reader=lambda: pod_config,
                    quota_reader=env.quota_reader,
                    claude_reader=env.claude_reader,
                    now=env.current_time(),
                )
            except launch.Refused as exc:
                reason_text = exc.detail or launch.REFUSAL_HINTS.get(exc.code, exc.code)
                raise StartReadyRefused(
                    exc.code,
                    reason_text,
                    {'code': exc.code, 'detail': exc.detail},
                ) from None
            selected_route = dict(route_selection['selected'])

            _check_pod_role_holds(pod_config)
            slot_info = _check_pod_build_slots(pod_config, pod_rows, env=env)
            memory_info = _check_memory(env, policy=policy)
            _check_pressure(env, dir_fd=state_dir_fd, policy=policy)
            load_info = _host_load(env)

            task_slug = f'issue-{issue_number}'
            worktree_path = env.resolved_worktrees_root() / env.project / task_slug
            _ensure_worktree_absent(worktree_path)
            if not prepare and (reason := _seated_issue_reasons(env, {issue_number}).get(issue_number)):
                raise StartReadyRefused('issue_already_seated', f'GitHub issue #{issue_number}: {reason}.',
                                        {'issue': issue_number, 'reason': reason})
            unseen = {'job': task_slug, 'worktree': str(worktree_path)}
            if prepare and (tabs := [handle for handle, row in _list_live_local_terminals(env, include_disconnected=True).items()
                                     if row.get('worktreePath') == str(worktree_path) and handle not in seen]):
                raise StartReadyRefused(        # Before the folder is made: the next sweep can take this issue again.
                    'coordinator_tabs_unseen', f"Tabs open at {worktree_path}: {', '.join(tabs)}", {'unseen': unseen})

            record: dict[str, Any] = {
                'schema': RECORD_SCHEMA,
                'project': env.project,
                'repository': env.repo_slug,
                'issue': issue_number,
                'task_slug': task_slug,
                'worktree': str(worktree_path),
                'state': 'reserved',
                'boot_id': env.current_boot_id(),
                'started_at': env.current_time(),
                'route': dict(selected_route),
                'tier': tier,
                'route_skips': route_selection.get('skips') or [],
                'terminal_handle': None,
                'incarnation_id': None,
                'lead_run': lead_run,
                **({'code_dependency': pin} if pin else {}),
            }
            if reserve_only:
                record['source'] = 'watch'
            _write_state_record(state_dir_fd, issue_number, record)

            if reserve_only and not prepare:
                attempt.admitted = True
                return 0, {'ok': True, 'issue': issue_number, 'state': 'reserved', 'lead_run': lead_run}

            import ce_orca_names as metadata

            issue_title = issue_row.get('title') if isinstance(issue_row, dict) else None
            worktree_display = metadata.task_display_name(
                task_slug,
                issue_title=issue_title,
                issue_number=issue_number,
            )

            if prepare:
                try:
                    _add_watch_worktree(task_slug, worktree_path, display_name=worktree_display,
                                        **({'base': base} if pin else {}))
                    add_rc, add_out, add_err = 0, '', ''
                except (OSError, ValueError, subprocess.SubprocessError, launch.Refused) as exc:
                    add_rc, add_out, add_err = 1, '', type(exc).__name__
            else:
                add_rc, add_out, add_err = env.exec(
                    [
                        'omctl', 'tasks', 'add',
                        env.project, task_slug, base,
                        '--branch-prefix', 'orca',
                        '--display-name', worktree_display,
                        *(['--after', str(pin['issue'])] if pin else []),
                        'apply',
                    ],
                    timeout=60,
                )
            if add_rc == 4:
                record['state'] = 'unknown'
                record['detail'] = 'Worktree created; Orca metadata pending (exit 4).'
                _write_state_record(state_dir_fd, issue_number, record)
                raise StartReadyRefused(
                    'worktree_metadata_pending',
                    f'Worktree {worktree_path} was created, but Orca metadata failed (exit 4); retained for diagnosis.',
                    {'worktree': str(worktree_path), 'rc': add_rc},
                )
            if add_rc != 0:
                # A missing path cannot rule out Git or Orca effects, including
                # work that outlives a timed-out command.
                record['state'] = 'unknown'
                record['detail'] = (add_err or add_out).strip()[:300] or f'omctl tasks add exited {add_rc}'
                _write_state_record(state_dir_fd, issue_number, record)
                raise StartReadyRefused(
                    'worktree_add_failed',
                    f'omctl tasks add failed for {task_slug} (exit {add_rc}); creation outcome retained as unknown.',
                    {'worktree': str(worktree_path), 'rc': add_rc, 'retained_unknown': True},
                )
            try:
                created_info = os.lstat(worktree_path)
            except OSError as exc:
                record['state'] = 'unknown'
                record['detail'] = f'omctl tasks add exited 0, but {worktree_path} could not be verified: {exc}'
                _write_state_record(state_dir_fd, issue_number, record)
                raise StartReadyRefused(
                    'worktree_add_unverified',
                    f'omctl tasks add exited 0, but worktree {worktree_path} could not be verified; retained for diagnosis.',
                    {'worktree': str(worktree_path)},
                ) from None
            if stat.S_ISLNK(created_info.st_mode) or not stat.S_ISDIR(created_info.st_mode):
                record['state'] = 'unknown'
                record['detail'] = f'omctl tasks add exited 0, but {worktree_path} is not a real directory.'
                _write_state_record(state_dir_fd, issue_number, record)
                raise StartReadyRefused(
                    'worktree_add_unverified',
                    f'omctl tasks add exited 0, but {worktree_path} is not a real directory; retained for diagnosis.',
                    {'worktree': str(worktree_path)},
                )
            reserved_detail = launch.reserved_role_worktree_reason(
                worktree_path, worktrees_root=env.resolved_worktrees_root(), check_git=True,
            )
            if reserved_detail is not None:
                record['state'] = 'failed_no_effect'
                record['detail'] = reserved_detail
                _write_state_record(state_dir_fd, issue_number, record)
                raise StartReadyRefused(
                    'reserved_role_worktree',
                    reserved_detail,
                    {'worktree': str(worktree_path)},
                )

            launcher = (
                env.launch_coordinator
                if callable(env.launch_coordinator)
                else launch.start_guarded_coordinator
            )

            def launch_once():
                # Watch made this folder a moment ago and its path had no tab, so a tab here now is new: never an old
                # coordinator's. A live coordinator here still stops the launch.
                new = tuple(handle for handle, row in _list_live_local_terminals(env, include_disconnected=True).items()
                            if row.get('worktreePath') == str(worktree_path)) if prepare else ()
                return launcher(
                    worktree_path,
                    dict(selected_route),
                    issue_number=issue_number,
                    lead_run=lead_run,
                    target=DEFAULT_TARGET,
                    **({'prepare_only': True} if prepare else {}),
                    **({'seen': new} if new else {}),
                    **({'skips': record['route_skips']} if record['route_skips'] and env.launch_coordinator is None else {}),
                )

            try:
                try:
                    launched = launch_once()
                except launch.Refused as exc:
                    if not (prepare and exc.code == 'coordinator_tabs_unseen' and exc.nothing_started):
                        raise
                    launched = launch_once()        # A tab opened in that same second.
            except launch.Refused as exc:
                if exc.nothing_started or exc.code in ('coordinator_active', 'coordinator_lock_busy', 'reserved_role_worktree'):
                    record['state'] = 'failed_no_effect'
                    record['detail'] = exc.detail or exc.code
                    _write_state_record(state_dir_fd, issue_number, record)
                    raise StartReadyRefused(exc.code, exc.detail or exc.code, {
                        'worktree': str(worktree_path),
                        # Twice in a row a tab opened here. No later sweep starts in this folder, so Watch says so.
                        **({'unseen': dict(unseen, made=True)} if exc.code == 'coordinator_tabs_unseen' else {}),
                    }) from None
                record['state'] = 'unknown'
                record['detail'] = exc.detail or exc.code
                _write_state_record(state_dir_fd, issue_number, record)
                raise StartReadyRefused(
                    'launch_unknown',
                    f'Coordinator launch for issue #{issue_number} failed ({exc.code}); state retained for diagnosis.',
                    {'code': exc.code, 'worktree': str(worktree_path)},
                ) from None
            except Exception as exc:
                record['state'] = 'unknown'
                record['detail'] = f'{type(exc).__name__}: {exc}'
                _write_state_record(state_dir_fd, issue_number, record)
                raise StartReadyRefused(
                    'launch_unknown',
                    f'Coordinator launch for issue #{issue_number} ended with unknown state ({type(exc).__name__}); retained for diagnosis.',
                    {'worktree': str(worktree_path)},
                ) from None

            term_info = launched.get('terminal') if isinstance(launched, dict) and isinstance(launched.get('terminal'), dict) else {}
            record['terminal_handle'] = term_info.get('handle')
            record['incarnation_id'] = term_info.get('incarnationId')
            if not isinstance(launched, dict) or launched.get('ok') is not True:
                code = str(launched.get('code') if isinstance(launched, dict) and launched.get('code') else 'launch_unconfirmed')
                detail_msg = str(
                    launched.get('detail')
                    if isinstance(launched, dict) and launched.get('detail')
                    else f'Coordinator start for issue #{issue_number} was not confirmed; retained for diagnosis.'
                )
                record['state'] = 'unknown'
                record['detail'] = detail_msg
                _write_state_record(state_dir_fd, issue_number, record)
                raise StartReadyRefused(
                    code,
                    detail_msg,
                    {
                        'issue': issue_number,
                        'worktree': str(worktree_path),
                        'terminal_handle': record['terminal_handle'],
                        'confirmed': bool(launched.get('confirmed')) if isinstance(launched, dict) else False,
                        'prompt_sent': bool(launched.get('prompt_sent')) if isinstance(launched, dict) else False,
                    },
                )

            if prepare:
                record.update(state='unknown', prepared=True, detail='Watch prepared a pane; receipt and prompt are unconfirmed.',
                              terminal=term_info)
                _write_state_record(state_dir_fd, issue_number, record)
                attempt.admitted = True
                attempt.defer_weekly = True
                return 0, {
                    'ok': True,
                    'issue': issue_number,
                    'state': 'prepared',
                    'terminal': term_info,
                    'route': dict(selected_route),
                }

            record['state'] = 'launched'
            record['confirmed'] = True
            record['prompt_sent'] = bool(launched.get('prompt_sent'))
            _write_state_record(state_dir_fd, issue_number, record)
            attempt.admitted = True

            return 0, {
                'ok': True,
                'dry_run': False,
                'repository': env.repo_slug,
                'issue': issue_number,
                'title': issue_row['title'],
                'goal': f'Deliver #{issue_number}',
                'worktree': str(worktree_path),
                'route': dict(selected_route),
                'route_selection': {
                    'step_index': route_selection['step_index'],
                    'fallback': bool(route_selection.get('fallback')),
                    'skips': list(route_selection.get('skips') or ()),
                },
                'terminal': dict(term_info),
                'lead_run': lead_run,
                'slots': slot_info,
                'load': load_info,
                'memory': memory_info,
                'active_command_coordinators': counts.working + 1,
                'working_coordinators': counts.working + 1,
                'waiting_or_parked_coordinators': counts.waiting_or_parked,
                'resumable_coordinators': counts.resumable,
                'resumable_objectives': counts.resumable_objectives,
                'settled_records': settled_records,
            }
    except StartReadyRefused as exc:
        body = {
            'ok': False,
            'refused': True,
            'code': exc.code,
            'repository': env.repo_slug,
            'message': exc.message,
            'detail': exc.detail,
        }
        if include_queue_state:
            body['queue_state'] = _classify_refusal_non_start(exc.code)
        if isinstance(exc.detail, dict) and exc.detail.get('unseen'):
            body['unseen'] = exc.detail['unseen']
        if prepare and attempt_box:
            if attempt_box[0].eligible is not None:
                body['eligible'] = len(attempt_box[0].eligible)
            if attempt_box[0].weekly_error is not None:
                body['weekly_recorded'] = False
                body['weekly_error'] = attempt_box[0].weekly_error
        return 3, body


def render_text(result: dict[str, Any]) -> str:
    """Stable, deterministic human-readable output for `omctl tasks start-ready`."""
    if result.get('refused'):
        return f"Refused ({result.get('code', 'refused')}): {result.get('message', '')}"
    if result.get('state') == 'sequenced':
        return (f"Recorded #{result['issue']} after reviewed #{result['dependency']} at {result['head']}. "
                "Watch can start it once it is ready.")
    if result.get('waits_view'):
        from ce_telegram_relay import format_china_time

        lines = [f"Coordinator waits for {result['repository']}"]
        for row in result['coordinators']:
            label = f"#{row['issue']} ({row['title']})" if row['issue'] else row['title']
            idle_since = row['idle_since']
            since = f" since {format_china_time(idle_since, result['now'])}" if idle_since else ''
            lines.append(f"  {label} · {row['state']}{since}")
            for wait in row['waits'] or ():
                lines.append(f"    {wait['type']}:{wait['value']} since "
                             f"{format_china_time(wait['since'], result['now'])}")
            if row['waits'] is None:
                lines.append('    Waits unavailable')
        if result.get('lead_asks_text'):
            lines.append(result['lead_asks_text'])
        return '\n'.join(lines)
    if not result.get('dry_run'):
        route = result.get('route') or {}
        route_str = f"{route.get('agent', '?')}/{route.get('model', '?')}/{route.get('effort', '?')}"
        term = result.get('terminal') or {}
        handle = term.get('handle') or 'unknown'
        lines = [
            f"start-ready {result['repository']} [started]",
            f"  issue: #{result['issue']} ({result.get('title', '')})",
            f"  goal: {result.get('goal', '')}",
            f"  worktree: {result.get('worktree', '')}",
            f"  route: {route_str}",
            f"  terminal: {handle}",
        ]
        resumable = result.get('resumable_coordinators') or 0
        if resumable:
            lines.append(f"  resumable: {resumable}")
        settled = result.get('settled_records') or ()
        if settled:
            summary = ', '.join(
                f"#{item['issue']} ({item['state']}: {item['reason']})"
                for item in settled
            )
            lines.append(f"  settled: {summary}")
        return '\n'.join(lines)
    lines = [
        f"start-ready {result['repository']} [dry-run]",
    ]
    if 'working_coordinators' in result:
        waiting = result.get('waiting_or_parked_coordinators') or 0
        resumable = result.get('resumable_coordinators') or 0
        lines.append(
            f"  coordinators: {result['working_coordinators']} working "
            f"({waiting} waiting, {resumable} resumable)"
        )
    memory = result.get('admission', {}).get('memory', {})
    if 'message' in memory:
        lines.append('  memory: ' + memory['message'])
    elif 'available_bytes' in memory:
        lines.append(f"  memory: {memory['available_bytes'] / admission.GIB:.2f} GiB available "
                     f"({memory['minimum_available_bytes'] / admission.GIB:g} GiB required)")
        headroom = memory['workload_headroom_bytes']
        if headroom is not None:
            lines.append(f"  workload memory: {headroom / admission.GIB:.2f} GiB of headroom "
                         f"({memory['minimum_workload_headroom_bytes'] / admission.GIB:g} GiB required)")
    load = result.get('admission', {}).get('load', {})
    if load.get('available'):
        lines.append(f"  CPU load: {load['load_1m']:.2f} on {load['cpu_count']} cores")
    pressure = result.get('admission', {}).get('pressure', {})
    if isinstance(pressure, dict) and 'message' in pressure:
        lines.append('  pressure: ' + pressure['message'])
    active = result.get('admission', {}).get('refusals') or ()
    if result.get('admission', {}).get('refusals', ()) is None:
        lines.append('  refusal history: unavailable')
    if active:
        reason = active[-1].get('reason')
        if isinstance(reason, str):
            lines.append(f'  latest recorded refusal: {reason}')
    lines.append(f"  eligible: {len(result.get('eligible') or ())}")
    for row in result.get('eligible') or ():
        lines.append(f"    - #{row['number']}: {row['title']} "
                     f"[priority:{row['priority']}, position {row['position']}, {row['reason']}]")
    lines.append(f"  excluded: {len(result.get('excluded') or ())}")
    for row in result.get('excluded') or ():
        lines.append(f"    - #{row['number']}: {row['title']} [priority:{row['priority']}, {row['reason']}]")
    return '\n'.join(lines)


def parse_args(argv: list[str] | None) -> tuple[str | None, int | None, str | None]:
    """Strictly parse `--dry-run` or `--issue <N>`. Reject every other flag or positional.

    Returns `(mode, issue_number, error_message)`.
    """
    tokens = list(sys.argv[1:] if argv is None else argv)
    dry_run = False
    issue_raw: str | None = None
    positionals: list[str] = []
    idx = 0
    while idx < len(tokens):
        token = tokens[idx]
        if token == '--dry-run':
            if dry_run:
                return None, None, 'Duplicate flag: --dry-run'
            dry_run = True
            idx += 1
        elif token == '--issue':
            if issue_raw is not None:
                return None, None, 'Duplicate flag: --issue'
            if idx + 1 >= len(tokens):
                return None, None, 'Missing value for --issue (expected a positive GitHub issue number).'
            issue_raw = tokens[idx + 1]
            idx += 2
        elif token.startswith('--issue='):
            if issue_raw is not None:
                return None, None, 'Duplicate flag: --issue'
            issue_raw = token.split('=', 1)[1]
            idx += 1
        elif token.startswith('-'):
            return None, None, f'Unsupported option: {token} (only --dry-run or --issue <number> is supported)'
        else:
            positionals.append(token)
            idx += 1

    if positionals:
        return None, None, f'Unexpected arguments: {" ".join(positionals)}'
    if dry_run and issue_raw is not None:
        return None, None, '--dry-run and --issue cannot be combined.'
    if not dry_run and issue_raw is None:
        return (
            None,
            None,
            'Specify --dry-run to preview or --issue <number> to start one issue. '
            'Usage: omctl tasks start-ready (--dry-run | --issue <number>)',
        )
    if dry_run:
        return 'dry_run', None, None
    assert issue_raw is not None
    if ISSUE_ARG_RE.fullmatch(issue_raw) is None:
        return None, None, f'Invalid --issue value {issue_raw!r} (expected a positive integer 1..9999999).'
    return 'start', int(issue_raw), None


def main(argv: list[str] | None = None, *, env: StartReadyEnv | None = None) -> int:
    import argparse

    tokens = list(sys.argv[1:] if argv is None else argv)
    window_flags = ('--freeze-window', '--cleanup-window', '--release-window')
    if any(token.partition('=')[0] in window_flags for token in tokens):
        if len(tokens) == 1:
            tokens = tokens[0].split('=', 1)
        if len(tokens) != 2 or tokens[0] not in window_flags or not _WINDOW_NAME.fullmatch(tokens[1]):
            print('Specify only --freeze-window NAME, --cleanup-window NAME or --release-window NAME.', file=sys.stderr)
            return 2
        return _window_command(env or StartReadyEnv(), *tokens)

    sequence = argparse.ArgumentParser(add_help=False, allow_abbrev=False, exit_on_error=False)
    sequence.add_argument('--after', type=int, action='append')
    sequence.add_argument('--waits', action='count', default=0)
    try:
        options, rest = sequence.parse_known_args(tokens)
    except argparse.ArgumentError as exc:
        print(f'Error: {exc}', file=sys.stderr)
        return 2
    mode, issue_number, err = parse_args(rest)
    after = options.after or []
    if after and (len(after) != 1 or mode != 'start' or not 1 <= after[0] <= 9_999_999):
        err = '--after accepts one positive issue number with --issue.'
    if options.waits and (options.waits != 1 or mode != 'dry_run'):
        err = '--waits is available only with --dry-run.'
    if err is not None:
        print(f'Error: {err}', file=sys.stderr)
        return 2
    if options.waits:
        code, result = run_waits(env=env)
    elif mode == 'dry_run':
        code, result = run_dry_run(env=env)
    else:
        assert issue_number is not None
        code, result = run_start_issue(issue_number, env=env, **({'after': after[0]} if after else {}))
    stream = sys.stderr if code >= 2 else sys.stdout
    print(render_text(result), file=stream)
    return code
