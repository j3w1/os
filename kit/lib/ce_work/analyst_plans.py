"""Read and mark the status and issue references on Analysts' existing PLAN.md files."""
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import fcntl
from itertools import islice
import os
from pathlib import Path
import re
import secrets
import stat

from ce_core import OWNER, REPO
from ce_roles_thin import status_directory

MAX_PLANS = 128
MAX_LINE = 4096
MAX_PLAN_BYTES = 4 * 1024 * 1024
# Replacing a one-byte Workboard status with 'closed' can add five bytes.
MAX_WORKBOARD_GROWTH = len(b'closed') - 1
HEADER_LINES = 5
MAX_UNFILED_ITEMS = 32
MAX_UNFILED_ITEM_CHARS = 160
MAX_STATUS_REASON_CHARS = 160
CHINA_TZ = timezone(timedelta(hours=8))
CLOSED_PLAN = re.compile(rb'^Workboard: [0-9]+ / closed(?:\s|$)')
WORKBOARD_LINE_RE = re.compile(rb'^(Workboard:\s*[0-9]+\s*/\s*)([^\s\r\n]+)')
STATUS_PREFIX_RE = re.compile(r'^status(?::|\s|$)', re.ASCII | re.IGNORECASE)
CLOSED_STATUS_RE = re.compile(r'^Status: Closed \(([0-9]{4}-[0-9]{2}-[0-9]{2}), ([^()\r\n]+)\)$', re.ASCII)
UNFILED_PREFIX_RE = re.compile(r'^unfiled(?::|\s|$)', re.ASCII | re.IGNORECASE)
UNFILED_EMPTY_MARKERS = frozenset({'none', '0', '-', '\u2014'})
ISSUE = re.compile(
    r'(?<![\w./-])((?:[a-z0-9][a-z0-9-]{0,38}/)?[a-z0-9][a-z0-9._-]{0,79})?'
    r'#([1-9][0-9]{0,8})(?![\w#])', re.ASCII | re.IGNORECASE,
)


@dataclass(frozen=True)
class OpenPlan:
    project: str
    slug: str
    touches: tuple[tuple[str, int], ...]
    touches_complete: bool
    unfiled: tuple[str, ...] = ()
    unfiled_complete: bool = True
    status_complete: bool = True


@dataclass(frozen=True)
class PlanInventory:
    plans: tuple[OpenPlan, ...]
    complete: bool
    unreadable: tuple[str, ...] = ()


def _read_header(path, owner_uid):
    directory = status_directory(path.parent, private=False)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
        with os.fdopen(fd, 'rb') as plan:
            info = os.fstat(plan.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner_uid
                    or info.st_nlink != 1 or info.st_mode & 0o022):
                return None
            lines = [plan.readline(MAX_LINE + 1) for _ in range(HEADER_LINES)]
            return lines if all(len(line) <= MAX_LINE for line in lines) else None
    finally:
        os.close(directory)


def _valid_status_reason(reason):
    from ce_redact import credential_literals

    if not isinstance(reason, str):
        return None
    cleaned = reason.strip()
    if (not cleaned or len(cleaned) > MAX_STATUS_REASON_CHARS
            or '(' in cleaned or ')' in cleaned
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned)
            or not cleaned.isprintable()
            or credential_literals(cleaned)):
        return None
    return cleaned


def _explicit_status_state(header, *, path=None):
    """Inspect header lines for an explicit `Status: Closed (YYYY-MM-DD, reason)` marker.

    Returns 'closed' for one valid closed marker, 'none' when no Status header is present,
    or 'malformed' when any Status-prefixed line is invalid, ambiguous, or non-UTF-8.
    With a path, report malformed input to the operator without quoting its contents.
    """
    def malformed(number):
        if path is not None:
            raise ValueError(f'malformed_plan_status: {path}, line {number}. '
                             'Omit the status or use one Status: Closed (YYYY-MM-DD, reason) line.')
        return 'malformed'

    status_lines = []
    for number, raw in enumerate(header, 1):
        if not raw:
            continue
        try:
            text = raw.decode('utf-8').removesuffix('\n').removesuffix('\r')
        except UnicodeDecodeError:
            if raw[:6].lower() == b'status':
                return malformed(number)
            continue
        if STATUS_PREFIX_RE.match(text):
            status_lines.append((number, text))
    if not status_lines:
        return 'none'
    if len(status_lines) != 1:
        return malformed(' and line '.join(str(n) for n, _ in status_lines))
    number, text = status_lines[0]
    match = CLOSED_STATUS_RE.fullmatch(text)
    if match is None:
        return malformed(number)
    date_str, reason = match.groups()
    try:
        date.fromisoformat(date_str)
    except ValueError:
        return malformed(number)
    if _valid_status_reason(reason) is None:
        return malformed(number)
    return 'closed'


def _status_state(header):
    """Return 'closed', 'open', or 'malformed' for a plan header."""
    explicit = _explicit_status_state(header)
    if explicit != 'none':
        return explicit
    if header and CLOSED_PLAN.match(header[0]):
        return 'closed'
    return 'open'


def plan_closed(evidence_root, project, slug, *, owner_uid):
    """Whether this one plan says it is closed. A plan that is missing or unreadable is not proved closed."""
    try:
        header = _read_header(Path(evidence_root) / project / 'analysts' / slug / 'PLAN.md', owner_uid)
    except (OSError, ValueError):
        return False
    return header is not None and _status_state(header) == 'closed'


def _unfiled(line):
    """Parse optional bounded line 4 (`Unfiled:`) immediately under line 3 (`Touches:`).

    Legacy plans without line 4 (EOF, blank line, heading, or prose) remain valid with no inferred items.
    An explicit `Unfiled:` line fails closed when empty, malformed, oversized, non-printable, or secret-shaped.
    """
    from ce_redact import credential_literals

    if not line:
        return (), True
    try:
        text = line.decode('utf-8').removesuffix('\n').removesuffix('\r')
    except UnicodeDecodeError:
        return (), False
    if not text.startswith('Unfiled:'):
        # Reject wrong-case or missing-colon `unfiled` headers fail-closed; ignore legacy prose/headings.
        if UNFILED_PREFIX_RE.match(text):
            return (), False
        return (), True
    content = text[len('Unfiled:'):].strip()
    if not content or any(ord(ch) < 32 or ord(ch) == 127 for ch in content) or not content.isprintable():
        return (), False
    if credential_literals(content):
        return (), False
    if content.lower() in UNFILED_EMPTY_MARKERS:
        return (), True
    raw_parts = re.split(r'[,;]', content)
    items = []
    for raw in raw_parts:
        item = ' '.join(raw.split())
        if not item or len(item) > MAX_UNFILED_ITEM_CHARS or item.lower() in UNFILED_EMPTY_MARKERS:
            return (), False
        items.append(item)
    if not items or len(items) > MAX_UNFILED_ITEMS:
        return (), False
    return tuple(dict.fromkeys(items)), True


def _touches(line):
    try:
        text = line.decode('utf-8').removesuffix('\n').removesuffix('\r')
    except UnicodeDecodeError:
        return (), False
    if not text.startswith('Touches:'):
        return (), False
    refs, repository, end = [], None, 0
    content = text[len('Touches:'):]
    complete = True
    matches = list(ISSUE.finditer(content))
    for match in matches:
        name, number = match.groups()
        if name:
            repository = name.lower() if '/' in name else f'{OWNER}/{name.lower()}'
        elif repository is None or not re.fullmatch(r'[\s,]+', content[end:match.start()]):
            complete = False
            repository = None
        if repository is not None:
            refs.append((repository, int(number)))
        end = match.end()
    # A numeric reference that failed the token grammar is unresolved, including a leading zero.
    if len(re.findall(r'#[0-9]', content)) != len(matches):
        complete = False
    return tuple(dict.fromkeys(refs)), complete


def _scan_plan_paths(paths, owner_uid):
    rows = []
    unreadable = []
    for path in sorted(paths):
        project, slug = path.parent.parent.parent.name, path.parent.name
        if not REPO.fullmatch(project) or not REPO.fullmatch(slug):
            continue
        label = f'{project}/{slug}'
        try:
            header = _read_header(path, owner_uid)
        except (OSError, ValueError):
            unreadable.append(label)
            continue
        if header is None:
            unreadable.append(label)
            continue
        status = _status_state(header)
        if status == 'closed':
            continue
        touches, complete = _touches(header[2])
        unfiled, unfiled_ok = _unfiled(header[3])
        rows.append(OpenPlan(project, slug, touches, complete, unfiled, unfiled_ok,
                             status_complete=(status == 'open')))
    return rows, unreadable


def scan_open_plans(evidence_root, *, owner_uid):
    """Scan open Analyst PLAN.md files, explicitly tracking unreadable or partial inventory reads."""
    root = Path(evidence_root)
    try:
        if not root.is_dir():
            return PlanInventory((), False, ('inventory',))
        paths = list(islice(root.glob('*/analysts/*/PLAN.md'), MAX_PLANS + 1))
    except OSError:
        return PlanInventory((), False, ('inventory',))
    if len(paths) > MAX_PLANS:
        return PlanInventory((), False, ('inventory',))
    rows, unreadable = _scan_plan_paths(paths, owner_uid)
    return PlanInventory(tuple(rows), not unreadable, tuple(unreadable))


def unfiled_summary(evidence_root, *, owner_uid):
    """Return positive Unfiled: entries of open Analyst plans, or status='unknown' on any partial/malformed read."""
    inventory = scan_open_plans(evidence_root, owner_uid=owner_uid)
    items = tuple((f'{plan.project}/{plan.slug}', plan.unfiled) for plan in inventory.plans if plan.unfiled)
    malformed = tuple(
        f'{plan.project}/{plan.slug}' for plan in inventory.plans
        if not plan.unfiled_complete or not plan.status_complete
    )
    complete = inventory.complete and not malformed
    return {
        'complete': complete,
        'status': 'unknown' if not complete else ('unfiled' if items else 'none'),
        'items': items,
        'unreadable': list(dict.fromkeys((*inventory.unreadable, *malformed))),
    }


def read_open_plans(evidence_root, *, owner_uid):
    """Return open plans, including forming and legacy plans without resolved references."""
    paths = list(islice(Path(evidence_root).glob('*/analysts/*/PLAN.md'), MAX_PLANS + 1))
    if len(paths) > MAX_PLANS:
        raise ValueError('Analyst plan inventory exceeds its read limit.')
    rows, _ = _scan_plan_paths(paths, owner_uid)
    return rows


def close_all_plans(plans, issue_state, *, live_plans=None):
    """Prepare the existing Close-all card's list using positive closed-state evidence; wait while Unfiled: remains."""
    return [plan for plan in plans if plan.status_complete
            and plan.touches_complete and plan.touches
            and plan.unfiled_complete and not plan.unfiled
            and (live_plans is None or (plan.project, plan.slug) in live_plans)
            and all(issue_state(ref) == 'CLOSED' for ref in plan.touches)]


def live_analyst_plans(orca_call, *, status_root=None, analysts_root=None):
    """Return frozenset of live (project, slug) Analyst plans from Orca + validated `.analyst` records, or None."""
    from ce_coordinator_launch import Refused, _validate_analysts_root_dir, scan_folder_analyst_records

    try:
        root = str(_validate_analysts_root_dir() if analysts_root is None else analysts_root)
    except (OSError, ValueError, Refused):
        return None
    try:
        reply = orca_call('worktree', 'list', '--environment', 'local', '--limit', '1000',
                          timeout=5, bounded_read=True)
    except Exception:
        return None
    if not isinstance(reply, dict):
        return None
    if 'result' in reply:
        if reply.get('ok') is not True:
            return None
        payload = reply.get('result')
    else:
        payload = reply
    if not isinstance(payload, dict) or payload.get('truncated') is True:
        return None
    worktrees = payload.get('worktrees')
    if not isinstance(worktrees, list) or len(worktrees) >= 1000:
        return None
    live_ids = {
        row['id'] for row in worktrees
        if isinstance(row, dict)
        and row.get('path') == root
        and row.get('isMainWorktree') is False
        and isinstance(row.get('id'), str)
    }
    scan = scan_folder_analyst_records(status_root=status_root)
    if not isinstance(scan, dict) or not scan.get('ok'):
        return None
    return frozenset(
        (rec['studied_repo'], rec['task_slug'])
        for rec in scan['records']
        if isinstance(rec, dict) and rec.get('workspace_id') in live_ids
    )


def _format_closed_date(closed_date):
    if closed_date is None:
        return datetime.now(CHINA_TZ).strftime('%Y-%m-%d')
    if not isinstance(closed_date, str) or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', closed_date):
        raise ValueError('invalid_closed_date')
    date.fromisoformat(closed_date)
    return closed_date


def mark_plan_closed(evidence_root, project, slug, *, owner_uid, closed_date=None, reason='analyst closed',
                     check_only=False):
    """Atomically prepend `Status: Closed (YYYY-MM-DD, reason)` to one PLAN.md.

    check_only stops after the same locked read and checks. A later write always reads the plan again.
    A save at the exchange is kept. A writer holding the old file open can still lose writes made after verification.
    """
    from ce_manage import _read_regular_at, _renameat2_exchange

    if not isinstance(project, str) or not isinstance(slug, str) or not REPO.fullmatch(project) or not REPO.fullmatch(slug):
        raise ValueError('invalid_plan_target')
    date_str = _format_closed_date(closed_date)
    cleaned_reason = _valid_status_reason(reason)
    if cleaned_reason is None:
        raise ValueError('invalid_closed_reason')
    folder = Path(evidence_root) / project / 'analysts' / slug
    try:
        directory = status_directory(folder, private=False)
    except FileNotFoundError:
        return 'missing'
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        try:
            fd = os.open('PLAN.md', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
        except FileNotFoundError:
            return 'missing'
        with os.fdopen(fd, 'rb') as plan:
            info = os.fstat(plan.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner_uid
                    or info.st_nlink != 1 or info.st_mode & 0o022):
                raise ValueError('plan_unreadable')
            raw = plan.read(MAX_PLAN_BYTES + MAX_LINE + MAX_WORKBOARD_GROWTH + 1)
        before_sig = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        header = raw[:HEADER_LINES * (MAX_LINE + 1)].splitlines(keepends=True)[:HEADER_LINES]
        for number, line in enumerate(header, 1):
            if len(line) > MAX_LINE:
                raise ValueError(f'plan_header_too_long: {folder / "PLAN.md"}, line {number}. '
                                 f'Use at most {MAX_LINE} bytes. The status form is Status: Closed (YYYY-MM-DD, reason).')
        explicit = _explicit_status_state(header, path=folder / 'PLAN.md')
        if explicit == 'closed' and header[0].startswith(b'Status: Closed ('):
            # Allow retries when our leading marker took an otherwise bounded plan over the limit.
            if len(raw) - len(header[0]) <= MAX_PLAN_BYTES + MAX_WORKBOARD_GROWTH:
                return 'already_closed'
        if len(raw) > MAX_PLAN_BYTES:
            raise ValueError(f'plan_too_large: {folder / "PLAN.md"}. Use at most {MAX_PLAN_BYTES} bytes.')
        if explicit == 'closed':
            return 'already_closed'
        first_line = header[0] if header else b''
        updated_line = WORKBOARD_LINE_RE.sub(rb'\1closed', first_line, count=1)
        if len(updated_line) > MAX_LINE:
            raise ValueError(f'plan_header_too_long: {folder / "PLAN.md"}, line 1. '
                             f'Shorten the Workboard line so its closed form fits in {MAX_LINE} bytes.')
        if check_only:
            return 'open'
        body = updated_line + raw[len(first_line):]
        marker = f'Status: Closed ({date_str}, {cleaned_reason})\n'.encode('utf-8')
        mode = info.st_mode & 0o777
        tmp_name = '.PLAN.md.' + secrets.token_hex(8)
        tmp_fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                         mode, dir_fd=directory)
        staged = None
        try:
            with os.fdopen(tmp_fd, 'wb') as out:
                staged = os.fstat(out.fileno())
                out.write(marker)
                out.write(body)
                out.flush()
                os.fchmod(out.fileno(), mode)
                os.fsync(out.fileno())
                staged = os.fstat(out.fileno())
            cur = os.stat('PLAN.md', dir_fd=directory, follow_symlinks=False)
            cur_sig = (cur.st_dev, cur.st_ino, cur.st_size, cur.st_mtime_ns, cur.st_ctime_ns)
            if (not stat.S_ISREG(cur.st_mode) or cur.st_uid != owner_uid
                    or cur.st_nlink != 1 or cur.st_mode & 0o022 or cur_sig != before_sig):
                raise ValueError('plan_modified_concurrently')
            _renameat2_exchange(directory, tmp_name, 'PLAN.md')
        except BaseException:
            try:
                remaining = os.stat(tmp_name, dir_fd=directory, follow_symlinks=False)
                if staged is not None and os.path.samestat(staged, remaining):
                    os.unlink(tmp_name, dir_fd=directory)
            except OSError:
                pass
            raise

        def matches(name, expected, data):
            try:
                found, saved = _read_regular_at(directory, name, folder / name, max_bytes=len(data),
                                                require_single_link=True)
            except (ValueError, OSError):
                return False
            # Exchange changes ctime. Check the displaced inode, permissions and exact contents.
            return (found is not None and os.path.samestat(found, expected) and saved == data
                    and (found.st_mode, found.st_uid, found.st_gid, found.st_mtime_ns)
                    == (expected.st_mode, expected.st_uid, expected.st_gid, expected.st_mtime_ns))

        marked = marker + body
        if matches(tmp_name, info, raw):
            os.unlink(tmp_name, dir_fd=directory)
            if not matches('PLAN.md', staged, marked):
                raise ValueError(f'plan_modified_concurrently: inspect {folder / "PLAN.md"}')
            return 'marked'
        # Only roll back our marker. A second save can race the exchange back, too.
        if matches('PLAN.md', staged, marked):
            try:
                _renameat2_exchange(directory, tmp_name, 'PLAN.md')
            except (OSError, ValueError):
                pass
            else:
                if matches(tmp_name, staged, marked):
                    os.unlink(tmp_name, dir_fd=directory)
                    raise ValueError(f'plan_modified_concurrently: inspect {folder / "PLAN.md"}')
        raise ValueError(f'plan_modified_concurrently: inspect {folder / "PLAN.md"} and {folder / tmp_name}')
    finally:
        try:
            fcntl.flock(directory, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(directory)


def plan_backfill_closed(evidence_root, *, owner_uid, live_plans, closed_date=None,
                         reason='retired plan backfill', apply=False, live_recheck=None):
    """Plan or apply explicit `Status: Closed (...)` markers on retired plans with no live Analyst workspace."""
    if live_plans is None:
        raise ValueError('live_plans_unavailable')
    date_str = _format_closed_date(closed_date)
    cleaned_reason = _valid_status_reason(reason)
    if cleaned_reason is None:
        raise ValueError('invalid_closed_reason')
    root = Path(evidence_root)
    if not root.is_dir():
        raise ValueError('evidence_root_missing')
    paths = list(islice(root.glob('*/analysts/*/PLAN.md'), MAX_PLANS + 1))
    if len(paths) > MAX_PLANS:
        raise ValueError('Analyst plan inventory exceeds its read limit.')
    candidates, already_closed, live, malformed, unreadable = [], [], [], [], []
    for path in sorted(paths):
        project, slug = path.parent.parent.parent.name, path.parent.name
        if not REPO.fullmatch(project) or not REPO.fullmatch(slug):
            continue
        label = f'{project}/{slug}'
        try:
            header = _read_header(path, owner_uid)
        except (OSError, ValueError):
            unreadable.append(label)
            continue
        if header is None:
            unreadable.append(label)
            continue
        explicit = _explicit_status_state(header)
        if explicit == 'malformed':
            malformed.append(label)
            continue
        if explicit == 'closed':
            already_closed.append(label)
            continue
        if (project, slug) in live_plans:
            live.append(label)
            continue
        candidates.append((project, slug, label))
    marked = []
    if apply:
        for project, slug, label in candidates:
            if callable(live_recheck):
                current_live = live_recheck()
                if current_live is None:
                    raise ValueError('live_plans_unavailable')
                if (project, slug) in current_live:
                    live.append(label)
                    continue
            outcome = mark_plan_closed(
                root, project, slug, owner_uid=owner_uid, closed_date=date_str, reason=cleaned_reason,
            )
            if outcome == 'marked':
                marked.append(label)
            elif outcome == 'already_closed':
                already_closed.append(label)
    return {
        'mode': 'apply' if apply else 'plan',
        'date': date_str,
        'reason': cleaned_reason,
        'would_mark': [] if apply else [label for _, _, label in candidates],
        'marked': marked,
        'already_closed': sorted(already_closed),
        'live': sorted(live),
        'malformed': malformed,
        'unreadable': unreadable,
    }


def github_issue_states(refs, call):
    """Read exact GitHub issue states in bounded batches using the existing owner runner."""
    return {ref: issue['state'] for ref, issue in _github_issues(refs, call, 'number state').items()}


def github_issue_lifecycles(refs, call):
    """Read current issue state and the latest closure, including after a reopen."""
    fields = 'number state timelineItems(last:1,itemTypes:[CLOSED_EVENT]){nodes{... on ClosedEvent{id createdAt}}}'
    lifecycles = {}
    for ref, issue in _github_issues(refs, call, fields).items():
        if issue['state'] == 'CLOSED':
            lifecycles[ref] = ('CLOSED', None, None)
            continue
        timeline = issue.get('timelineItems')
        nodes = timeline.get('nodes') if isinstance(timeline, dict) else None
        if nodes == []:
            lifecycles[ref] = ('OPEN', None, None)
        elif isinstance(nodes, list) and len(nodes) == 1 and isinstance(nodes[0], dict):
            value = nodes[0].get('createdAt')
            event_id = nodes[0].get('id')
            try:
                closed_at = datetime.fromisoformat(value) if isinstance(value, str) else None
            except ValueError:
                continue
            if (closed_at is not None and closed_at.tzinfo is not None
                    and isinstance(event_id, str) and 0 < len(event_id) <= 256 and event_id.isprintable()):
                lifecycles[ref] = ('OPEN', closed_at, event_id)
    return lifecycles


def _github_issues(refs, call, issue_fields):
    import json
    import time

    from ce_pod_reads import successful_status

    refs = sorted(set(refs))
    issues = {}
    deadline = time.monotonic() + 12
    for offset in range(0, len(refs), 100):
        timeout = min(5, deadline - time.monotonic())
        if timeout <= 0:
            break
        batch = refs[offset:offset + 100]
        fields = []
        for index, (repo, number) in enumerate(batch):
            owner, name = repo.split('/')
            fields.append(f'r{index}:repository(owner:{json.dumps(owner)},name:{json.dumps(name)})'
                          f'{{nameWithOwner issue(number:{number}){{{issue_fields}}}}}')
        query = 'query {' + ' '.join(fields) + '}'
        rc, raw, _ = call(['gh', 'api', 'graphql', '--raw-field', 'query=' + query],
                          timeout=timeout, bounded_read=True)
        response = successful_status(0, raw) or {}
        data, errors = response.get('data'), response.get('errors', [])
        if not isinstance(data, dict) or not isinstance(errors, list) or rc not in (0, 1) or (rc and not errors):
            continue
        paths = [error.get('path') if isinstance(error, dict) else None for error in errors]
        if any(not isinstance(path, list) or not path or not isinstance(path[0], str) for path in paths):
            continue
        failed = {path[0] for path in paths}
        for index, (repo, number) in enumerate(batch):
            alias = f'r{index}'
            if alias in failed:
                continue
            result = data.get(alias)
            if not isinstance(result, dict) or str(result.get('nameWithOwner')).lower() != repo:
                continue
            issue = result.get('issue')
            if (isinstance(issue, dict) and type(issue.get('number')) is int and issue['number'] == number
                    and issue.get('state') in ('OPEN', 'CLOSED')):
                issues[repo, number] = issue
    return issues
