"""Orca sidebar naming standard (FB-17, Appendix B).

Pure formatting helpers for every Orca seat plus one ``apply()`` entry point
that drives ``orca worktree set`` and ``orca terminal rename``.

Rules:
- Never repeat the repository name (Orca draws the ``[repo]`` pill).
- Never leak raw branch slugs into display names.
- Keep comments to one line, <=60 characters, updated or cleared at state changes.
- Worker tabs get a readable title from their dispatcher (``orca terminal rename``), never ``worker-task_<id>``.
"""
from __future__ import annotations

from contextlib import contextmanager
import errno
import inspect
import json
import os
import pathlib
import re
import select
import socket
import stat
import struct
import subprocess
import sys
import time
import uuid

REMOTE_ORCA_ENV = ('ORCA_ENVIRONMENT', 'ORCA_PAIRING_CODE', 'ORCA_REMOTE_PAIRING')

COMMENT_LIMIT = 60
PLACE_TIMEOUT_S = 10
LEAD_REPO_LIMIT = 34
BOARD_STATUSES = ('todo', 'in-progress', 'in-review', 'completed')
SEATS = ('director', 'lead', 'analyst', 'coordinator', 'worker_shared', 'worker_child')

DEFAULT_ROUTES = {
    'director': ('opus', 'med'),
    'lead': ('sonnet', 'med'),
    'analyst': ('opus', 'high'),
    'coordinator': ('gemini-4-neon', 'medium'),
}
OPUS_LEAD_REPOS = frozenset({'os', 'pod'})
_TAB_PREFIX = {
    'director': 'Director',
    'lead': 'Lead',
    'analyst': 'Analyst',
    'coordinator': 'Coordinator',
}
_MODEL_SHORT = (
    ('claude-opus', 'opus'),
    ('claude-sonnet', 'sonnet'),
    ('claude-haiku', 'haiku'),
    ('claude-fable', 'fable'),
    ('gemini-4-neon', 'neon'),
    ('gemini-helium', 'helium'),
    ('gemini-4-hydrogen', 'hydrogen'),
    ('gpt-6.2-sol', 'sol'),
    ('gpt-6.1-sol', 'sol'),
    ('gpt-6.1-terra', 'terra'),
    ('gpt-6.3-astra', 'astra'),
    ('gpt-6.2-astra', 'astra'),
    ('gpt-6-luna', 'luna'),
)
_EFFORT_SHORT = {'medium': 'med', 'med': 'med', 'low': 'low', 'high': 'high', 'xhigh': 'xhigh'}
_STATUS_MAP = {
    'todo': 'todo', 'queued': 'todo', 'reserved': 'todo', 'parked': 'todo', 'idle': 'todo',
    'in-progress': 'in-progress', 'active': 'in-progress', 'working': 'in-progress',
    'running': 'in-progress', 'starting': 'in-progress',
    'in-review': 'in-review', 'review': 'in-review', 'gate': 'in-review',
    'completed': 'completed', 'done': 'completed', 'merged': 'completed', 'closed': 'completed',
    'retired': 'completed', 'installed edge': 'completed',
}
_BRANCH_PREFIX = re.compile(r'^(?:refs/heads/|om/|orca/|feat/|fix/|chore/|bugfix/|hotfix/)', re.I)
_VERSION = re.compile(r'[0-9]{1,4}(?:\.[0-9]{1,4}){2}(?:[-+][0-9A-Za-z.-]{1,32})?\Z')
_PROFILE = re.compile(r'[a-z][a-z0-9-]{0,31}\Z')
_TAB_BRACKET_RE = re.compile(r'\[[^\]]*\]')
_TAB_ID_TOKEN_RE = re.compile(
    r'\b(?:worker-task_[0-9a-f]+|task_[0-9a-f]+|ctx_[A-Za-z0-9_-]+|run_[A-Za-z0-9_-]+|'
    r'term_[A-Za-z0-9_-]+|op-[0-9a-f]{12}|oq-[0-9a-f]{8,24}|pod-coord-[A-Za-z0-9_-]+|pes-\d+|'
    r'(?:issue-\d+|\d+|[A-Za-z0-9._-]+):a\d+(?:\.\d+)*|'
    r'issue-\d+\s+a\d+(?:\.\d+)*|a\d+(?:\.\d+)*|'
    r'(?=[0-9a-f]*[0-9])(?=[0-9a-f]*[a-f])[0-9a-f]{12,64})\b|'
    r'\b(?:refs/heads/|om/|orca/|agent/|hermes/)\S+',
    re.I,
)
_TAB_PROFILE_RE = re.compile(
    r'\b(?:build-fast|build-deep|ui-light|ui-design|review-fast|review-deep|scout-fast|scout-deep|scout)\b',
    re.I,
)
_TAB_PATH_RE = re.compile(
    r'(?<!\S)(?:~\/[^\s]*|\.\.?\/[^\s]*|\/[^\s]*|[A-Za-z0-9._-]+(?:\/[A-Za-z0-9._-]+)+)',
)


def _scrub_tab_topic(text: str | None, *, limit: int = LEAD_REPO_LIMIT) -> str:
    """Scrub raw assignment markers, IDs, paths, profile tokens, and bar separators from Analyst/Coordinator tab topics."""
    clean = ' '.join(str(text or '').split())
    if not clean:
        return ''
    if is_branch_slug(clean):
        return ''
    clean = _TAB_BRACKET_RE.sub(' ', clean).replace('[', ' ').replace(']', ' ')
    clean = _TAB_ID_TOKEN_RE.sub(' ', clean)
    clean = _TAB_PATH_RE.sub(' ', clean)
    clean = _TAB_PROFILE_RE.sub(' ', clean)
    clean = clean.replace('\u2502', ' ').replace('⚑', ' ')
    clean = ' '.join(clean.split()).strip(' \t·\u2502:,-;/')
    if not clean or is_branch_slug(clean) or raw_name(clean):
        return ''
    return format_comment(clean, limit=limit)


def short_model(model: str) -> str:
    """Shorten a full or prefixed model id to its sidebar chip name."""
    raw = str(model or '').strip().lower()
    if '/' in raw:
        raw = raw.rsplit('/', 1)[-1]
    for prefix, short in _MODEL_SHORT:
        if raw == prefix or raw.startswith(prefix + '-'):
            return short
    return raw


def short_effort(effort: str) -> str:
    """Shorten a reasoning effort token for sidebar tab titles."""
    raw = str(effort or '').strip().lower()
    return _EFFORT_SHORT.get(raw, raw)


def route_label(model: str, effort: str) -> str:
    """Format ``<model>/<effort>`` for tab titles and Pod task titles."""
    m, e = short_model(model), short_effort(effort)
    if not m or not e:
        raise ValueError('Route label requires both model and effort.')
    return f'{m}/{e}'


def _owner_branch_prefixes() -> tuple[str, ...]:
    # Lazy import keeps `python3 -I om_orca_names.py dev-lead-place ...` stdlib-only.
    try:
        from om_core import GITHUB_USER, OWNER
    except ModuleNotFoundError:
        return ()
    return tuple(dict.fromkeys(p for p in (str(OWNER or '').strip(), str(GITHUB_USER or '').strip()) if p))


def is_branch_slug(value: str) -> bool:
    """Return True if ``value`` looks like a raw git branch slug."""
    text = str(value or '').strip()
    if not text:
        return False
    if _BRANCH_PREFIX.match(text):
        return True
    if any(text.lower().startswith(owner.lower() + '/') for owner in _owner_branch_prefixes()):
        return True
    if ' ' not in text and ('/' in text or (text == text.lower() and text.count('-') >= 2)):
        return True
    return False


def clean_topic(topic: str, *, max_words: int = 5, repo: str | None = None) -> str:
    """Normalize a human topic: strip repeated repo names, refuse raw branch slugs, cap words."""
    text = ' '.join(str(topic or '').split())
    if not text:
        raise ValueError('Topic must not be empty.')
    if is_branch_slug(text):
        raise ValueError(f'Display name must not leak a raw branch slug: {text!r}')
    if repo:
        esc = re.escape(repo.strip())
        text = re.sub(rf'^\[\s*{esc}\s*\]\s*[-:·]?\s*', '', text, flags=re.I)
        text = re.sub(rf'^{esc}\s*[-:·/]\s*', '', text, flags=re.I)
        text = re.sub(rf'\s*[-:·]\s*{esc}$', '', text, flags=re.I)
        text = ' '.join(text.split())
    if not text or (repo and text.lower() == repo.strip().lower()):
        raise ValueError('Topic must not repeat the repository name alone.')
    if is_branch_slug(text):
        raise ValueError(f'Display name must not leak a raw branch slug: {text!r}')
    words = text.split()
    return ' '.join(words[:max_words])


def format_comment(text: str | None, *, limit: int = COMMENT_LIMIT) -> str:
    """Format a one-line Orca sidebar comment bounded to <=60 chars."""
    clean = ' '.join(str(text or '').split())
    if not clean:
        return ''
    if len(clean) <= limit:
        return clean
    head = clean[:limit - 1]
    return (head.rsplit(' ', 1)[0] if ' ' in head else head) + '…'


LEAD_NAME = '◆ Lead'


def lead_label(project: str | None = None) -> str:
    """Name the lead's repository even under the Director's shared project chip."""
    project = ' '.join(str(project or '').split())
    return LEAD_NAME + (' · ' + project if project else '')


_GENERIC_ISSUE_SLUG = re.compile(r'issue-(\d+)\Z', re.ASCII | re.IGNORECASE)
_ISSUE_BRACKET_PREFIX = re.compile(r'^\[\s*[^\]]{1,24}\s*\]\s*[-:·–—]?\s*')
_ISSUE_TAG_PREFIX = re.compile(
    r'^(?:PES|EEL|SEAL|RFC|P[0-3]|BUG|FIX|FEAT|CHORE|DOCS|WIP)(?:-\d+)?\s*[:\-–—]\s*',
    re.IGNORECASE,
)
_ISSUE_CONTROL_CHARS = re.compile(r'[\x00-\x1f\x7f-\x9f]+')
_ISSUE_TRAILING_PUNCT = ',;:—–-([/'
ISSUE_DISPLAY_LIMIT = 160


def generic_issue_number(task: str | None) -> int | None:
    """Return the positive issue number for a generic ``issue-N`` worktree slug, else ``None``."""
    match = _GENERIC_ISSUE_SLUG.fullmatch(str(task or '').strip())
    if not match:
        return None
    number = int(match.group(1))
    return number if number >= 1 else None


def is_generic_issue_display_name(display: str | None, issue_number: int) -> bool:
    """Return True when ``display`` is empty or a generic placeholder for ``issue_number``."""
    text = ' '.join(str(display or '').split())
    if not text:
        return True
    low = text.lower()
    if low in (f'#{issue_number}', f'issue #{issue_number}', f'issue-{issue_number}', f'issue {issue_number}'):
        return True
    return is_branch_slug(text)


def issue_display_name(issue_number: int, title: str | None, *, max_words: int = 5) -> str:
    """Format an issue-tied Orca worktree display name: ``#N <up to 5 plain words>``.

    Drops leading prefixes like ``PES:``, ``P1:``, ``EEL:``, ``SEAL:`` or ``[P1]``, strips control
    characters, stays Unicode-safe, and falls back to ``#N`` when no usable words remain."""
    if type(issue_number) is not int or issue_number < 1:
        raise ValueError(f'Issue number must be a positive integer: {issue_number!r}')
    limit_words = max(1, int(max_words))
    text = _ISSUE_CONTROL_CHARS.sub(' ', str(title or ''))
    text = ' '.join(text.split())
    same_issue = re.compile(rf'^#{issue_number}\b\s*[:\-–—]?\s*')
    while text:
        updated = _ISSUE_BRACKET_PREFIX.sub('', text, count=1)
        updated = _ISSUE_TAG_PREFIX.sub('', updated, count=1)
        updated = same_issue.sub('', updated, count=1)
        updated = ' '.join(updated.split())
        if updated == text:
            break
        text = updated
    words = text.split()[:limit_words]
    while words:
        cleaned = words[-1].rstrip(_ISSUE_TRAILING_PUNCT)
        if cleaned:
            words[-1] = cleaned
            break
        words.pop()
    short = ' '.join(words)
    prefix = f'#{issue_number}'
    if not short or is_branch_slug(short):
        return prefix
    budget = ISSUE_DISPLAY_LIMIT - len(prefix) - 1
    if len(short) > budget:
        head = short[:budget]
        short = (head.rsplit(' ', 1)[0] if ' ' in head else head).rstrip(_ISSUE_TRAILING_PUNCT)
    return f'{prefix} {short}' if short and not is_branch_slug(short) else prefix


def issue_branch(display: str) -> str:
    """Use the short title. Git worktree add -b refuses to reuse an existing branch."""
    title = re.sub(r'^#\d+\s*', '', display)
    slug = re.sub('[^a-z0-9]+', '-', title.casefold())[:80].strip('-')
    return 'om/' + (slug or 'task')


def task_issue_number(task: str) -> int | None:
    """Resolve the last issue number used in a numbered task's default display name."""
    match = _TASK_ISSUE_SUFFIX.search(task)
    return int(match.group(1)) if match else None


def task_display_name(task: str, *, issue_title: str | None = None, issue_number: int | None = None) -> str:
    """Default display name for a task worktree.

    When ``issue_title`` is given and an issue number is known (passed explicitly or extracted from
    ``task``), returns ``#N <short title>`` via :func:`issue_display_name`. Otherwise falls back to
    the slug format: ``sidebar-rule-654`` -> ``Sidebar rule #654``, dropping a trailing ``-vM``
    version suffix and capping the job at five words."""
    words = [word for word in str(task or '').split('-') if word]
    if not words:
        raise ValueError('Task name must not be empty.')
    slug = '-'.join(words)
    issues = []
    match = _TASK_ISSUE_SUFFIX.search(slug)
    if match:
        issues.append('#' + match.group(1))
        words = slug[:match.start()].split('-')
    while len(words) > 1 and words[-1].isascii() and words[-1].isdigit():
        issues.insert(0, '#' + words.pop())
    resolved_issue = issue_number if issue_number is not None else task_issue_number(slug)
    if issue_title is not None and resolved_issue is not None:
        named = issue_display_name(resolved_issue, issue_title)
        if named != f'#{resolved_issue}':
            return named
    job = ' '.join(words[:5])
    return ' '.join([job[:1].upper() + job[1:], *issues])


_TASK_ISSUE_SUFFIX = re.compile(r'-(\d+)(?:-v\d+)?\Z', re.ASCII | re.IGNORECASE)
_TITLE_ROUTE = re.compile(r'[a-z][a-z0-9.-]*/(?:low|med|high|xhigh|max)\Z')


#: The `⚑ <card>` segment: the first 11 characters of an owner-card ID (`om_owner_requests.IDENT`).
_TITLE_CARD = re.compile(r'⚑ oq-[0-9a-f]{8}\Z')


def title_problems(title: str | None, seat: str, *, route: str | None = None, workspace: str | None = None,
                   repo: str | None = None, exception_card: str | None = None,
                   card_known: bool = False) -> list[str]:
    """What breaks the `<Role> │ model/effort[ │ job ≤34]` tab format for ``seat`` (empty when the title is well formed).

    ``route`` (`model/effort`) must match when given; the job never repeats the role, workspace or repository and
    carries no raw branch slug, ID or path. Only a coordinator carries a trailing `⚑ <card>` segment. With
    ``exception_card`` the segment must name that approved card. ``card_known`` says the caller knows there is no
    approved card (a direct launch without --exception), so any segment is wrong. Otherwise (the advisory, which
    cannot see approvals) only the card syntax is checked; the launch receipt stays the approval authority."""
    if seat not in _TAB_PREFIX:
        raise ValueError(f'Unknown tab seat: {seat!r}')
    text = str(title or '')
    segments = text.split(' │ ')
    problems = []
    if text != ' '.join(text.split()) or any('│' in segment for segment in segments):
        problems.append('spacing')
    if segments[0] != _TAB_PREFIX[seat]:
        problems.append('role')
    route_segment = segments[1] if len(segments) > 1 else ''
    if seat == 'lead':
        project, _, route_segment = route_segment.rpartition(' · ')
        if not re.fullmatch(r'[A-Za-z0-9_.-]+', project) or (repo and project != repo):
            problems.append('repository')
    if not _TITLE_ROUTE.fullmatch(route_segment):
        problems.append('route')
    elif route and route_segment != route:
        problems.append('route')
    rest = segments[2:]
    card = rest.pop() if rest and rest[-1].startswith('⚑ ') else None
    if card is not None and seat != 'coordinator':
        problems.append('card')
    elif exception_card is not None:
        if card != '⚑ ' + exception_card[:11]:
            problems.append('card')
    elif card is not None and (card_known or not _TITLE_CARD.fullmatch(card)):
        problems.append('card')
    if len(rest) > 1:
        problems.append('segments')
    if rest:
        job = rest[0]
        if seat in ('director', 'lead') or len(job) > LEAD_REPO_LIMIT or _scrub_tab_topic(job) != job:
            problems.append('job')
        elif any(is_branch_slug(word) for word in job.split()):
            problems.append('raw name')
        else:
            for shown in (_TAB_PREFIX[seat], workspace, repo):
                shown = ' '.join(str(shown or '').split())
                if shown and re.search(rf'(?<![\w.-]){re.escape(shown)}(?![\w.-])', job, re.I):
                    problems.append('repeats ' + shown)
    return problems


STANDARD_TAB_ROLES = frozenset({
    *_TAB_PREFIX.values(),
    'Builder', 'Builder (deep)', 'Builder (UI)',
    'Reviewer', 'Reviewer (fast)', 'Reviewer (deep)',
    'Scout', 'Scout (deep)',
    'Designer', 'Challenger',
})
_TITLE_ROLE = re.compile(r'[A-Z][A-Za-z0-9]*(?: [A-Za-z0-9]+)*(?: \([A-Za-z0-9]+(?: [A-Za-z0-9]+)*\))?\Z')


def is_standard_tab_title(title: str | None) -> bool:
    """Return True when ``title`` matches `<Role> │ model/effort[ │ job ≤34]` or a valid known seat format."""
    text = str(title or '')
    if not text or text != ' '.join(text.split()):
        return False
    segments = text.split(' │ ')
    if any('│' in segment for segment in segments):
        return False
    seat = next((name for name, prefix in _TAB_PREFIX.items() if prefix == segments[0]), None)
    if seat is not None:
        return not title_problems(text, seat)
    if len(segments) not in (2, 3):
        return False
    role, route = segments[0], segments[1]
    if (role not in STANDARD_TAB_ROLES
            and (not _TITLE_ROLE.fullmatch(role) or len(role) > LEAD_REPO_LIMIT
                 or raw_name(role) or is_branch_slug(role) or _TAB_ID_TOKEN_RE.search(role))):
        return False
    if not _TITLE_ROUTE.fullmatch(route):
        return False
    if len(segments) == 3:
        job = segments[2]
        if (not job or len(job) > LEAD_REPO_LIMIT
                or raw_name(job) or any(is_branch_slug(word) for word in job.split())):
            return False
    return True


def display_name(seat: str, *, topic: str = '', version: str = '', profile: str = '',
                 repo: str | None = None) -> str | None:
    """Return the standardized Orca worktree display name for ``seat`` (or None if unchanged)."""
    if seat not in SEATS:
        raise ValueError(f'Unknown Orca seat: {seat!r}')
    if seat == 'director':
        return '★ Director'
    if seat == 'lead':
        return lead_label(repo)
    if seat == 'analyst':
        task = ' '.join(str(topic or '').split())
        if repo:
            task = re.sub(rf'^{re.escape(repo.strip())}\s*·\s*', '', task, flags=re.I)
        if task and ' ' not in task and not raw_name(task) and task.lower() != str(repo or '').strip().lower():
            return task                     # the Analyst's task slug, as its Lab workspace shows it
        return clean_topic(task, max_words=4, repo=repo)
    if seat == 'coordinator':
        return clean_topic(topic, max_words=5, repo=repo)
    if seat == 'worker_shared':
        return None
    prof = str(profile or '').strip().lower()
    if not _PROFILE.fullmatch(prof):
        raise ValueError(f'Invalid worker profile: {profile!r}')
    return prof + ' · ' + clean_topic(topic, max_words=4, repo=repo)


def tab_title(seat: str, *, model: str | None = None, effort: str | None = None,
              repo: str | None = None, topic: str | None = None,
              description: str | None = None, workspace: str | None = None,
              exception_card: str | None = None) -> str | None:
    """Return the standardized Orca tab title for ``seat`` (None for Pod workers)."""
    if seat not in SEATS:
        raise ValueError(f'Unknown Orca seat: {seat!r}')
    if seat not in _TAB_PREFIX:
        return None
    if seat == 'lead':
        default_model, default_effort = ('opus', 'med') if repo in OPUS_LEAD_REPOS else DEFAULT_ROUTES['lead']
    else:
        default_model, default_effort = DEFAULT_ROUTES[seat]
    raw_desc = topic if topic is not None else description
    desc = ''
    if raw_desc and seat not in ('director', 'lead'):
        raw_desc = ' '.join(raw_desc.split())
        for shown in (workspace, repo):
            if shown:
                label = re.escape(' '.join(shown.split()))
                raw_desc = re.sub(rf'(?<![\w.-]){label}(?![\w.-])', ' ', raw_desc, flags=re.I)
        desc = _scrub_tab_topic(raw_desc, limit=LEAD_REPO_LIMIT)
    route = route_label(model or default_model, effort or default_effort)
    if seat == 'lead' and repo:
        route = f'{repo} · {route}'
    segments = [_TAB_PREFIX[seat], route]
    if desc:
        segments.append(desc)
    if exception_card is not None:
        from om_owner_requests import IDENT
        if seat != 'coordinator' or not IDENT.fullmatch(exception_card):
            raise ValueError('Expected a coordinator owner-card ID.')
        segments.append('⚑ ' + exception_card[:11])
    return ' │ '.join(segments)


def board_status(seat: str, state: str | None = None, *, idle: bool = False) -> str | None:
    """Return the standardized Orca board status for ``seat``."""
    if seat not in SEATS:
        raise ValueError(f'Unknown Orca seat: {seat!r}')
    if seat == 'director':
        return 'in-progress'
    if seat == 'lead':
        return 'todo' if idle or str(state or '').strip().lower() == 'idle' else 'in-progress'
    if seat == 'analyst':
        return 'in-review' if str(state or '').strip().lower() in ('review', 'in-review') else 'in-progress'
    if seat == 'coordinator':
        key = str(state or 'in-progress').strip().lower()
        if key not in _STATUS_MAP:
            raise ValueError(f'Unknown board status: {state!r}')
        return _STATUS_MAP[key]
    if seat == 'worker_shared':
        return None
    return 'in-progress'


def pod_task_title(profile: str, model: str, effort: str, objective: str | int,
                   assignment: str, title: str) -> str:
    """Format the Pod worker task title (Appendix B.2)."""
    prof = str(profile or '').strip().lower()
    if not _PROFILE.fullmatch(prof):
        raise ValueError(f'Invalid worker profile: {profile!r}')
    obj, asg = str(objective or '').strip(), str(assignment or '').strip()
    clean = ' '.join(str(title or '').split())
    if not obj or not asg or not clean:
        raise ValueError('Pod task title requires objective, assignment, and title.')
    return f'{prof} · {route_label(model, effort)} · {obj}:{asg} {clean}'


def spec(seat: str, *, topic: str = '', version: str = '', profile: str = '',
         model: str | None = None, effort: str | None = None, comment: str | None = None,
         state: str | None = None, idle: bool = False, issue: int | None = None,
         repo: str | None = None) -> dict:
    """Build a complete metadata specification dict for ``apply()``."""
    if issue is not None and (type(issue) is not int or issue <= 0):
        raise ValueError('Issue number must be a positive integer.')
    workspace = display_name(seat, topic=topic, version=version, profile=profile, repo=repo)
    description = None if seat in ('analyst', 'coordinator') else topic
    return {
        'seat': seat,
        'display_name': workspace,
        'tab_title': (workspace if seat == 'worker_child'
                      else tab_title(seat, model=model, effort=effort, repo=repo, description=description,
                                     workspace=workspace)),
        'comment': None if comment is None else format_comment(comment),
        'board_status': board_status(seat, state=state, idle=idle),
        'issue': issue,
    }


def seat_metadata(seat: str, *, model: str | None = None, effort: str | None = None, status: str = 'in-progress',
                  comment: str | None = None, repo: str | None = None) -> dict:
    """``spec()`` for a standing role seat whose lifecycle names its board status (running, parked, retired)."""
    if status not in _STATUS_MAP:
        raise ValueError(f'Unknown board status: {status!r}')
    return dict(spec(seat, model=model, effort=effort, comment=comment, repo=repo), board_status=_STATUS_MAP[status])


def _run_orca(*argv: str, timeout: int = 30) -> dict:
    proc = subprocess.run(['orca-ide', *argv, '--json'], stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=timeout)
    try:
        reply = json.loads(proc.stdout)
    except ValueError:
        raise ValueError('Orca returned non-JSON output.') from None
    if not isinstance(reply, dict) or reply.get('ok') is not True:
        msg = ((reply.get('error') or {}).get('message') if isinstance(reply, dict) else None)
        raise ValueError('Orca rejected metadata update: ' + str(msg or 'unknown'))
    return reply['result']


def apply(worktree: str, metadata: dict, *, terminal: str | None = None, orca=None) -> list[tuple[str, ...]]:
    """Apply a ``spec()`` dict through ``orca worktree set`` and ``orca terminal rename``.

    Returns the list of argv tuples executed (useful for testing and auditing).
    """
    call = orca or _run_orca
    calls: list[tuple[str, ...]] = []
    wt_args = ['worktree', 'set', '--worktree', worktree]
    if metadata.get('display_name'):
        wt_args.extend(['--display-name', metadata['display_name']])
    if metadata.get('comment') is not None:
        wt_args.extend(['--comment', format_comment(metadata['comment'])])
    if metadata.get('board_status'):
        wt_args.extend(['--workspace-status', metadata['board_status']])
    if metadata.get('issue') is not None:
        wt_args.extend(['--issue', str(metadata['issue'])])
    if len(wt_args) > 4:
        call(*wt_args)
        calls.append(tuple(wt_args))
    title = metadata.get('tab_title')
    seat = metadata.get('seat')
    if terminal and title:
        term_args = ['terminal', 'rename', '--terminal', terminal, '--title', title]
        call(*term_args)
        calls.append(tuple(term_args))
    return calls


# ---------- Shared Orca inventory & worktree-placement helpers (carried from R5) ----------

ORCA_SNAPSHOT_LIMIT = 1000
METADATA_REGISTER_DEADLINE_SECONDS = 120.0
METADATA_REGISTER_POLL_SECONDS = 2.0
PARENT_REFUSAL = ('Cannot verify the project lead as the Orca parent for this caller. No worktree was created.\n'
                  'fix: use a verified seat or ask the project lead to create the task.')


class MetadataError(ValueError):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


def local_orca_env(base_env=None) -> dict[str, str]:
    """Return a subprocess environment stripped of remote Orca pairing/environment overrides."""
    source = os.environ if base_env is None else base_env
    return {k: v for k, v in source.items() if k not in REMOTE_ORCA_ENV}


def orca(*argv: str, timeout: float = 60, local: bool = False) -> dict:
    """Call `orca-ide ... --json` and return its `result` mapping, or raise MetadataError."""
    cmd = ['orca-ide', *argv]
    run_kwargs = {'stdin': subprocess.DEVNULL, 'capture_output': True, 'text': True, 'timeout': timeout}
    if local:
        if '--environment' not in argv and '--pairing-code' not in argv:
            cmd += ['--environment', 'local']
        run_kwargs['env'] = local_orca_env()
    cmd.append('--json')
    result = subprocess.run(cmd, **run_kwargs)
    try:
        reply = json.loads(result.stdout)
    except ValueError:
        raise ValueError('Orca metadata outcome is unknown; inspect this worktree before retrying.') from None
    if not isinstance(reply, dict) or reply.get('ok') is not True:
        err = reply.get('error') if isinstance(reply, dict) and isinstance(reply.get('error'), dict) else {}
        message = err.get('message')
        code = err.get('code')
        raise MetadataError('Orca metadata was not accepted: ' + str(message or 'unknown result'), code)
    payload = reply.get('result')
    if not isinstance(payload, dict):
        raise ValueError('Orca metadata outcome is unknown; inspect this worktree before retrying.')
    return payload


_REAL_ORCA = orca


def _call_local(native, argv: tuple[str, ...], *, timeout: float | None = None):
    """Invoke native Orca helper pinning local environment and remaining deadline timeout when supported."""
    if native is _REAL_ORCA:
        return orca(*argv, timeout=60 if timeout is None else timeout, local=True)
    kwargs = {}
    try:
        params = inspect.signature(native).parameters
    except (TypeError, ValueError):
        params = {}
    if timeout is not None and 'timeout' in params:
        kwargs['timeout'] = timeout
    if 'local' in params:
        kwargs['local'] = True
    return native(*argv, **kwargs)


def _rows(result, field):
    rows = result.get(field) if isinstance(result, dict) else None
    hosts = result.get('hostScope') if isinstance(result, dict) else None
    host_ids = hosts.get('hostIds') if isinstance(hosts, dict) else None
    if (not isinstance(rows, list) or result.get('truncated') is not False
            or type(result.get('totalCount')) is not int or result.get('totalCount') != len(rows)
            or not isinstance(hosts, dict) or not isinstance(host_ids, list)
            or any(not isinstance(host, str) or not host for host in host_ids)
            or len(set(host_ids)) != len(host_ids)
            or hosts.get('omittedHostIds') != [] or 'local' not in host_ids):
        raise ValueError('Orca presentation inventory is incomplete; nothing was changed.')
    return rows


def raw_name(value) -> bool:
    value = str(value or '').strip()
    return (not value or bool(re.search(r'(?:^|\s)(?:refs/heads/|om/|orca/|agent/|hermes/|term_|run_|ctx_)', value))
            or bool(re.search(r'\b[0-9a-f]{12,64}\b', value))
            or bool(re.search(r'you are|work(?:ing)? inside orca|read /etc/', value, re.I))
            or bool(re.match(r'(?:pes-\d+|pod-coord-)', value)))


def validate_parent(project, parent, *, expected_path=None, native=orca):
    import pathlib
    import om_core as c
    from om_owner_requests import text
    if parent is None:
        return None
    parent = text(parent, 512)
    result = _call_local(native, ('worktree', 'show', '--worktree', parent))
    row = result.get('worktree') if isinstance(result, dict) else None
    if not isinstance(row, dict):
        raise ValueError('Orca did not return the selected parent worktree.')
    if expected_path is not None and row.get('path') != expected_path:
        raise ValueError('Orca did not return the exact inferred parent worktree.')
    from om_shared_paths import GENERAL_PATH, PLATFORM
    if parent == 'path:' + GENERAL_PATH:
        if (project != PLATFORM or row.get('path') != GENERAL_PATH or row.get('hostId') != 'local'
                or not isinstance(row.get('id'), str) or pathlib.Path(GENERAL_PATH).is_symlink()):
            raise ValueError('General is the platform project\'s exact local folder context only.')
        return 'id:' + row['id']
    path = pathlib.Path(row.get('path', ''))
    root = c.HOME / 'worktrees'
    registered = path.parent.name == project or path.parent.name in c.config()['repos']
    if (not path.is_absolute() or path.parent.parent != root or not registered
            or row.get('isMainWorktree') is not False
            or row.get('hostId') != 'local' or not isinstance(row.get('id'), str)
            or not row['id'] or path.is_symlink()):
        raise ValueError('Parent must be an exact local task worktree in a registered repository.')
    return 'id:' + row['id']


def _verified_local_child(worktree, reply):
    """Prove exact local registered child worktree id and path before retrying metadata."""
    row = reply.get('worktree') if isinstance(reply, dict) else None
    if (not isinstance(row, dict) or row.get('hostId') != 'local' or row.get('isMainWorktree') is not False
            or row.get('path') != str(worktree) or not isinstance(row.get('id'), str) or not row['id']):
        raise MetadataError('Orca worktree registration did not match the created local checkout.', 'selector_mismatch')
    return row['id']


def created(project, worktree, *, parent=None, name=None, no_parent=False, native=orca,
            deadline_seconds=METADATA_REGISTER_DEADLINE_SECONDS, poll_interval=METADATA_REGISTER_POLL_SECONDS,
            monotonic=None, sleep=None):
    """Apply optional Orca worktree metadata (display name / parent) right after git worktree add.

    Orca 1.4.278 can take ~30-90s to register a newly created Git worktree. Only a typed
    ``selector_not_found`` refusal on the initial setter call is retried, under one bounded
    deadline (default 120s), and only after ``worktree show`` proves the exact local registered
    child ID and path. Other errors and ambiguous writes propagate immediately without retry.
    """
    tail = []
    if name:
        tail += ['--display-name', str(name)]
    if parent:
        tail += ['--parent-worktree', str(parent)]
    elif no_parent:
        tail += ['--no-parent']
    if not tail:
        return {'ok': True}
    selector = 'path:' + str(worktree)
    clock = monotonic or time.monotonic
    wait = sleep or time.sleep
    budget = max(0.0, float(deadline_seconds))
    interval = max(0.0, float(poll_interval))
    deadline = clock() + budget

    def _timeout_error():
        return MetadataError(
            f'Orca did not register {worktree} within {int(round(budget))}s (selector_not_found). '
            f'Inspect with `orca worktree show --environment local --worktree {selector} --json`, then apply '
            f'`orca worktree set --environment local --worktree {selector} ... --json`.',
            'selector_not_found',
        )

    def _set(selected, remaining):
        reply = _call_local(native, ('worktree', 'set', '--worktree', selected, *tail), timeout=remaining)
        if parent is not None or no_parent:
            _verified_local_child(worktree, reply)
            row = reply['worktree']
            expected = parent.removeprefix('id:') if parent else None
            if 'parentWorktreeId' not in row or row['parentWorktreeId'] != expected:
                raise MetadataError('Orca did not confirm the requested task parent.', 'parent_unconfirmed')

    remaining = deadline - clock()
    if remaining <= 0 and budget > 0:
        raise _timeout_error()
    try:
        _set(selector, min(60.0, max(0.001, remaining)) if budget > 0 else 0.001)
        return {'ok': True}
    except MetadataError as exc:
        if exc.code != 'selector_not_found':
            raise
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            raise _timeout_error() from None
        try:
            shown = _call_local(native, ('worktree', 'show', '--worktree', selector),
                                timeout=min(60.0, remaining))
        except MetadataError as exc:
            if exc.code != 'selector_not_found':
                raise
            remaining = deadline - clock()
            if remaining <= 0:
                raise _timeout_error() from None
            wait(min(interval, remaining))
            continue
        child_id = _verified_local_child(worktree, shown)
        remaining = deadline - clock()
        if remaining <= 0:
            raise _timeout_error() from None
        _set('id:' + child_id, min(60.0, remaining))
        return {'ok': True, 'worktree_id': child_id, 'retried': True}


def fetch_issue_title(project: str, issue_number: int, *, timeout: float = 5.0, runner=None) -> str | None:
    """Best-effort GitHub issue title lookup via ``gh issue view``. Returns ``None`` on any error."""
    if type(issue_number) is not int or issue_number < 1:
        return None
    proj = str(project or '').strip()
    if not proj:
        return None
    if '/' in proj:
        repo_slug = proj
    else:
        import om_settings
        owner = om_settings.core_snapshot()['github_user']
        repo_slug = f'{owner}/{proj}'
    cmd = ['gh', 'issue', 'view', str(issue_number), '--repo', repo_slug, '--json', 'title']
    try:
        if runner is not None:
            rc, out, _ = runner(cmd, timeout=timeout)
        else:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
                check=False,
            )
            rc, out = proc.returncode, proc.stdout
        if rc != 0 or not out:
            return None
        data = json.loads(out)
        title = data.get('title') if isinstance(data, dict) else None
        return title.strip() if isinstance(title, str) and title.strip() else None
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return None


class SocketUnavailable(OSError):
    """The default local Orca Unix socket is absent or unreachable (CLI fallback permitted)."""


class WitnessRefused(ValueError):
    """A security or protocol check failed on the local Orca socket (never fall back)."""
    code = None         # Orca's own error code, when it answered with one.


def _check_peer_cred(sock, expected_pid, expected_uid):
    size = struct.calcsize('3i')
    try:
        pid, peer_uid, _ = struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, size))
    except (OSError, struct.error) as exc:
        raise WitnessRefused('Orca runtime socket peer credentials could not be read.') from exc
    if pid != expected_pid or peer_uid != expected_uid:
        raise WitnessRefused('Orca runtime socket peer credentials do not match.')


@contextmanager
def orca_socket(runtime, deadline, methods):
    """Yield request(method, params) over the authenticated local Orca Unix socket, for the named `methods` only.

    Raises SocketUnavailable ONLY when the local runtime metadata or Unix socket is absent
    or unreachable. Any failed security check (owner, mode, symlink/ELOOP, cgroup, runtimeId,
    pidfd, SO_PEERCRED, malformed metadata/reply, or disallowed RPC method) raises WitnessRefused.
    """
    directory = pathlib.Path.home() / '.config/orca'
    try:
        info = directory.lstat()
    except FileNotFoundError as exc:
        raise SocketUnavailable('Orca profile directory is absent.') from exc
    except OSError as exc:
        raise WitnessRefused('Orca profile directory could not be verified.') from exc
    uid = os.getuid()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077:
        raise WitnessRefused('Orca profile is not private.')
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    try:
        meta_fd = os.open(directory / 'orca-runtime.json', flags)
    except FileNotFoundError as exc:
        raise SocketUnavailable('Orca runtime metadata is absent.') from exc
    except OSError as exc:
        raise WitnessRefused('Orca runtime metadata could not be opened safely.') from exc
    try:
        with os.fdopen(meta_fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077:
                raise WitnessRefused('Orca runtime metadata is not private.')
            raw_meta = stream.read(8193)
            if len(raw_meta) > 8192:
                raise WitnessRefused('Orca runtime metadata exceeded size limit.')
            metadata = json.loads(raw_meta.decode('utf-8'))
    except WitnessRefused:
        raise
    except (OSError, UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise WitnessRefused('Orca runtime metadata is invalid.') from exc
    if (not isinstance(metadata, dict)
            or metadata.get('runtimeId') != runtime
            or type(metadata.get('pid')) is not int or metadata['pid'] <= 1
            or not isinstance(metadata.get('authToken'), str) or not metadata['authToken']):
        raise WitnessRefused('Orca runtime changed.')
    transports = metadata.get('transports')
    if not isinstance(transports, list):
        raise WitnessRefused('Orca runtime transports are invalid.')
    endpoints = [entry['endpoint'] for entry in transports
                 if isinstance(entry, dict) and entry.get('kind') == 'unix' and isinstance(entry.get('endpoint'), str)]
    if len(endpoints) != 1:
        raise WitnessRefused('Orca has no exact local transport.')
    endpoint = pathlib.Path(endpoints[0])
    if endpoint.parent != directory or not re.fullmatch(r'o-[0-9]+-[0-9a-f]+\.sock', endpoint.name):
        raise WitnessRefused('Unexpected Orca runtime socket.')
    try:
        info = endpoint.lstat()
    except FileNotFoundError as exc:
        raise SocketUnavailable('Orca runtime socket is absent.') from exc
    except OSError as exc:
        raise WitnessRefused('Orca runtime socket could not be verified.') from exc
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077:
        raise WitnessRefused('Orca runtime socket is not private.')
    try:
        cgroup = pathlib.Path('/proc', str(metadata['pid']), 'cgroup').read_text().splitlines()
    except OSError as exc:
        raise WitnessRefused('Orca runtime cgroup could not be verified.') from exc
    if '0::/om.slice/om-workloads.slice/orca-serve.service' not in cgroup:
        raise WitnessRefused('Orca runtime left its service.')

    try:
        pidfd = os.pidfd_open(metadata['pid'])
    except OSError as exc:
        raise WitnessRefused('Orca runtime pidfd could not be opened.') from exc
    try:
        poller = select.poll()
        poller.register(pidfd, select.POLLIN)

        # Verify socket reachability and peer credentials up front so absent/unreachable
        # sockets raise SocketUnavailable before any RPC, while peer-cred failures refuse immediately.
        probe_rem = deadline - time.monotonic()
        if probe_rem <= 0:
            raise TimeoutError()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(probe_rem)
            try:
                probe.connect(str(endpoint))
            except OSError as exc:
                if exc.errno in (errno.ENOENT, errno.ECONNREFUSED, errno.ENOTCONN):
                    raise SocketUnavailable('Orca runtime socket is unreachable.') from exc
                raise WitnessRefused('Orca runtime socket connect failed.') from exc
            _check_peer_cred(probe, metadata['pid'], uid)
        if poller.poll(0):
            raise WitnessRefused('Orca runtime exited before read.')

        def request(method, params, *, call_deadline=None):
            if method not in methods:
                raise WitnessRefused(f'Disallowed Orca RPC method: {method}')
            eff_deadline = deadline if call_deadline is None else min(deadline, call_deadline)
            ident = str(uuid.uuid4())
            remaining = eff_deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError()
            message = {'id': ident, 'authToken': metadata['authToken'], 'method': method, 'params': params}
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(remaining)
                try:
                    connection.connect(str(endpoint))
                except OSError as exc:
                    if exc.errno in (errno.ENOENT, errno.ECONNREFUSED, errno.ENOTCONN):
                        raise SocketUnavailable('Orca runtime socket is unreachable.') from exc
                    raise WitnessRefused('Orca runtime socket connect failed.') from exc
                _check_peer_cred(connection, metadata['pid'], uid)
                connection.sendall((json.dumps(message) + '\n').encode())
                with connection.makefile('rb') as stream:
                    line = stream.readline(1024 * 1024 + 1)
            if len(line) > 1024 * 1024 or not line.endswith(b'\n') or time.monotonic() >= eff_deadline:
                raise WitnessRefused('Orca did not return a bounded reply.')
            try:
                reply = json.loads(line.decode('utf-8'))
            except (UnicodeDecodeError, ValueError, RecursionError) as exc:
                raise WitnessRefused('Orca returned malformed JSON reply.') from exc
            if (not isinstance(reply, dict) or reply.get('id') != ident
                    or reply.get('ok') is not True
                    or not isinstance(reply.get('_meta'), dict)
                    or reply['_meta'].get('runtimeId') != runtime
                    or 'result' not in reply):
                refused = WitnessRefused('Orca runtime reply did not match.')
                error = reply.get('error') if isinstance(reply, dict) and reply.get('id') == ident else None
                code = error.get('code') if isinstance(error, dict) else None
                if isinstance(code, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,60}', code):
                    refused.code = code
                raise refused
            if poller.poll(0):
                raise WitnessRefused('Orca runtime exited during the read.')
            return reply['result']
        yield request
    finally:
        os.close(pidfd)


def _set_dev_lead_place(runtime, worktree, order):
    """Orca's command line cannot set a place in the sidebar. This sends its one call for it, and can send only the
    `manualOrder` of the reserved os lead worktree."""
    lead = pathlib.Path.home() / 'worktrees/os/lead'
    if not re.fullmatch('[0-9a-f-]{36}::' + re.escape(str(lead)), worktree) or not 0 < order < 2 ** 53:
        raise WitnessRefused('Only the os lead gets a place.')
    with orca_socket(runtime, time.monotonic() + PLACE_TIMEOUT_S, frozenset({'worktree.set'})) as request:
        request('worktree.set', {'worktree': 'id:' + worktree, 'manualOrder': order})


def set_dev_lead_place(runtime, worktree, order):
    """None when Orca took the place, else a short code. The call runs in a child of j3w1, because the socket and its
    token are theirs; the token never leaves that child."""
    import om_core as c
    uid, gid = c.uidgid()
    owner = {'user': uid, 'group': gid, 'extra_groups': ()} if os.geteuid() == 0 else {}
    try:
        reply = subprocess.run(['/usr/bin/python3', '-I', __file__, 'dev-lead-place', runtime, worktree, str(order)],
                               **owner, env={'HOME': str(c.HOME), 'PATH': '/usr/bin'}, stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, timeout=2 * PLACE_TIMEOUT_S)
        return json.loads(reply.stdout)['code'] if reply.returncode == 0 else 'failed'
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return 'failed'


def _main():
    what, runtime, worktree, order = sys.argv[1:]
    if what != 'dev-lead-place':
        raise SystemExit(2)
    try:
        _set_dev_lead_place(runtime, worktree, int(order))
        code = None
    except (OSError, ValueError) as error:
        code = getattr(error, 'code', None) or type(error).__name__
    print(json.dumps({'code': code}))


if __name__ == '__main__':
    _main()
