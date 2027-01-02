"""Shared priority ordering for ready issues and stopped coordinators."""
from __future__ import annotations

import datetime as dt
import json
import re
import subprocess
import time

LEVELS = ('now', 'next', 'later')
LABELS = tuple('priority:' + level for level in LEVELS)
WAIT_LABELS = ('wait:date', 'wait:upstream', 'wait:event')
WAIT_LABEL_PREFIX = 'wait:'
HOLD_LABEL_PREFIX = 'on-hold:'
ISSUE_FIELDS = 'number,title,state,url,labels,createdAt,parent,blockedBy,body'
THREE_DAYS = 3 * 24 * 60 * 60
AGE_NOTE = re.compile(r'OS priority ageing: (later|next) → (next|now) after more than three days waiting \(source (label|issue|plan #[1-9][0-9]{0,6})\)\.')
PLAN_REF = re.compile(r'(?im)^\s*\*{0,2}(Parent|Requirements source):\*{0,2}\s*(?:SEAL\s+|Analyst plan\s+)?#([1-9][0-9]{0,6})(?!\d)')


def epoch(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = dt.datetime.fromisoformat(value)
        return parsed.timestamp() if parsed.tzinfo is not None else None
    except (ValueError, OverflowError, OSError):
        return None


def label_names(issue):
    raw = issue.get('labels')
    if not isinstance(raw, (list, tuple, set)):
        return set()
    return {
        label.get('name') if isinstance(label, dict) else label
        for label in raw
        if isinstance(label, str) or (isinstance(label, dict) and isinstance(label.get('name'), str))
    }


def valid_labels(labels):
    """Return True when `labels` is a list of strings or label dicts with string names."""
    return isinstance(labels, list) and all(
        isinstance(lbl, str) or (isinstance(lbl, dict) and isinstance(lbl.get('name'), str))
        for lbl in labels
    )


def hold_or_wait_labels(labels):
    """Return sorted `on-hold:*` and `wait:*` label names present in `labels`."""
    names = set()
    for label in labels:
        name = label.get('name') if isinstance(label, dict) else label
        if isinstance(name, str):
            names.add(name)
    return sorted(
        name for name in names
        if name.casefold().startswith((HOLD_LABEL_PREFIX, WAIT_LABEL_PREFIX))
    )


def _has_wait_or_hold_reason(row):
    reasons = row.get('reasons')
    if isinstance(reasons, (list, tuple)) and hold_or_wait_labels(reasons):
        return True
    reason = row.get('reason')
    if isinstance(reason, str) and hold_or_wait_labels(part.strip() for part in reason.split(';')):
        return True
    return False


def read_issue(repo, number, *, run=None):
    args = ['gh', 'issue', 'view', str(number), '--repo', repo, '--json', ISSUE_FIELDS]
    try:
        if run is None:
            result = subprocess.run(args, capture_output=True, text=True, timeout=15, check=False)
            rc, raw = result.returncode, result.stdout
        else:
            rc, raw, _ = run(args, timeout=15)
        issue = json.loads(raw) if rc == 0 and len(raw) <= 256 * 1024 else None
    except (OSError, ValueError, RecursionError, subprocess.TimeoutExpired):
        return None
    return issue if isinstance(issue, dict) and issue.get('number') == number else None


def read_issues(repo, numbers, *, run=None):
    """Read what priority, holds and tier need of several issues in one call; None when the call fails.

    An issue missing from the answer maps to None, like a failed read_issue. GitHub reports it as an error beside the
    others, and gh then exits 1, so the answer itself decides.
    """
    numbers = sorted({number for number in numbers if type(number) is int and number > 0})
    if not numbers:
        return {}
    owner, _, name = repo.partition('/')
    fields = 'number title state url body labels(first: 100) { nodes { name } } parent { url }'
    query = (f'query {{ repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{ '
             + ' '.join(f'i{number}: issue(number: {number}) {{ {fields} }}' for number in numbers) + ' } }')
    args = ['gh', 'api', 'graphql', '-f', f'query={query}']
    try:
        if run is None:
            raw = subprocess.run(args, capture_output=True, text=True, timeout=15, check=False).stdout
        else:
            _, raw, _ = run(args, timeout=15)
        found = json.loads(raw)['data']['repository'] if len(raw) <= 256 * 1024 * len(numbers) else None
    except (OSError, ValueError, KeyError, TypeError, RecursionError, subprocess.TimeoutExpired):
        return None
    if not isinstance(found, dict):
        return None
    issues = {}
    for number in numbers:
        issue = found.get(f'i{number}')
        labels = issue.get('labels') if isinstance(issue, dict) else None
        nodes = labels.get('nodes') if isinstance(labels, dict) else None
        issues[number] = ({**issue, 'labels': nodes}
                          if isinstance(nodes, list) and issue.get('number') == number else None)
    return issues


def plan_number(issue, repo):
    if not str(issue.get('title', '')).lstrip().upper().startswith('PES:'):
        return None
    parent = issue.get('parent')
    if parent is not None:
        if not isinstance(parent, dict):
            return 0
        match = re.fullmatch(r'https://github\.com/' + re.escape(repo) + r'/issues/([1-9][0-9]{0,6})',
                             str(parent.get('url', '')), re.IGNORECASE)
        return int(match.group(1)) if match else 0
    references = PLAN_REF.findall(str(issue.get('body') or '')[:8192])
    preferred = {int(number) for kind, number in references if kind.lower() == 'parent'}
    numbers = preferred or {int(number) for _, number in references}
    return next(iter(numbers)) if len(numbers) == 1 else 0 if numbers else None


def resolve(issue, repo, read_parent):
    """Resolve a direct label first, then the PES's recorded same-repo plan."""
    if issue is None:
        return 'unknown'
    direct = label_names(issue).intersection(LABELS)
    if direct:
        return next(iter(direct)).split(':')[1] if len(direct) == 1 else 'unknown'
    number = plan_number(issue, repo)
    if number is None:
        return 'later'
    if not number:
        return 'unknown'
    parent_issue = read_parent(number)
    if parent_issue is None or not re.match(r'(?:SEAL:|(?:Analyst\s+)?Plan\b)', str(parent_issue.get('title', '')), re.I):
        return 'unknown'
    inherited = label_names(parent_issue).intersection(LABELS)
    if len(inherited) > 1:
        return 'unknown'
    return next(iter(inherited)).split(':')[1] if inherited else 'later'


def rank(level):
    return LEVELS.index(level) if level in LEVELS else len(LEVELS)


def key(row, *, resumable=False):
    created = row.get('created_at')
    return (rank(row.get('priority')), not resumable, created if created is not None else float('inf'),
            row.get('number') or 0, row.get('objective') or '')


def blocker(issue):
    dependencies = issue.get('blockedBy')
    if not isinstance(dependencies, dict):
        return None
    nodes = dependencies.get('nodes')
    if not isinstance(nodes, list) or dependencies.get('totalCount') != len(nodes):
        return 'issue dependencies unavailable'
    for node in nodes:
        if (not isinstance(node, dict) or type(node.get('number')) is not int
                or not isinstance(node.get('state'), str)):
            return 'issue dependencies unavailable'
        if node['state'].upper() != 'CLOSED':
            return f"blocked on #{node['number']}"
    return None


WAITING_ISSUES_LIMIT = 1000
WAITING_CROSS_REPO_LIMIT = 8
# One read: every open number, and the texts only of the issues that carry a wait or hold label.
WAITING_ISSUES_JQ = ('[.[] | [.labels[].name] as $labels | {number, title, labels: $labels, texts: (if any($labels[]; '
                     'ascii_downcase | startswith("wait:") or startswith("on-hold:")) then '
                     '[., .comments[] | {at: .createdAt, body} | select(.body | test("Recheck|Waits on"; "i"))] '
                     'else [] end)}]')
MONTHS = ('jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec')
WAIT_LINE = re.compile(r'(?im)\b(Waits on|Recheck)\**:\**[ \t]*([^\n]*?)(?=\**\b(?:Check|Waits on|Recheck)\**:|$)')
WAIT_DATE = re.compile(r'\b(' + '|'.join(MONTHS) + r')[a-z]*\.? ([0-9]{1,2})\b(?:,? (20[0-9]{2})\b)?'
                       r'(?:(?:,| at)? ([0-9]{1,2}):([0-9]{2}))?', re.IGNORECASE)
OTHER_REPO_ISSUE = re.compile(r'\b(?:PR|pull request|Orca|Pod|Hermes|theme) #[0-9]+', re.IGNORECASE)
CROSS_REPO_ISSUE_REF = re.compile(r'(?<![\w/.-])([A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+)#([1-9][0-9]{0,6})\b')
ISSUE_REF = re.compile(r'(?<![\w/])#([1-9][0-9]{0,6})\b')
CHINA = dt.timezone(dt.timedelta(hours=8))


def _recheck_ends(line, written):
    """When the first China date in one Recheck line has passed: at its time, or at the end of its day."""
    found = WAIT_DATE.search(line)
    if found is None:
        return None
    month, day, year, hour, minute = found.groups()
    near = dt.datetime.fromtimestamp(written, CHINA)
    dates = []
    # No year is written: it is the one nearest to the day the line was written.
    for candidate in ([int(year)] if year else (near.year - 1, near.year, near.year + 1)):
        try:
            dates.append(dt.datetime(candidate, MONTHS.index(month.lower()) + 1, int(day), int(hour or 0),
                                     int(minute or 0), tzinfo=CHINA))
        except ValueError:
            continue
    if not dates:
        return None
    at = min(dates, key=lambda date: abs(date - near))
    return (at if hour else at + dt.timedelta(days=1)).timestamp()


def _wait_refs(texts, repo_key=None):
    newest = {}
    for text in texts:
        if not isinstance(text, dict) or not isinstance(text.get('body'), str) or (written := epoch(text.get('at'))) is None:
            raise ValueError('issue text unreadable')
        found = {}
        for kind, value in WAIT_LINE.findall(text['body']):
            found.setdefault(kind.lower(), []).append((value, written))
        newest.update(found)
    local_refs, cross_refs = set(), set()
    for line, _ in newest.get('waits on', ()):
        for repo, num in CROSS_REPO_ISSUE_REF.findall(line):
            norm = repo.lower()
            local_refs.add(int(num)) if repo_key and norm == repo_key else cross_refs.add((norm, int(num)))
        local_refs.update(int(n) for n in ISSUE_REF.findall(OTHER_REPO_ISSUE.sub('', CROSS_REPO_ISSUE_REF.sub('', line))))
    return newest.get('recheck', ()), sorted(local_refs), sorted(cross_refs)


def waiting_issue_blocker_states(issues, *, repository=None, external=None):
    """Per-waiting-issue blocker states and cross-repo targets (#1317, #489)."""
    if (not isinstance(issues, list) or len(issues) >= WAITING_ISSUES_LIMIT
            or any(not isinstance(issue, dict) or type(issue.get('number')) is not int
                   or not isinstance(issue.get('title'), str) or not valid_labels(issue.get('labels'))
                   or not isinstance(issue.get('texts'), list) for issue in issues)):
        raise ValueError('issue list unreadable')
    repo_key = repository.lower() if isinstance(repository, str) and repository else None
    numbers = {issue['number'] for issue in issues}
    max_open, ext, rows = (max(numbers) if numbers else 0), (external or {}), []
    for issue in sorted(issues, key=lambda item: item['number']):
        if not hold_or_wait_labels(issue['labels']):
            continue
        recheck, local_refs, cross_refs = _wait_refs(issue['texts'], repo_key)
        closed = [(f'#{n}', None) for n in local_refs if n not in numbers and n <= max_open]
        open_ = [f'#{n}' for n in local_refs if n in numbers]
        unreadable = []
        for repo, num in cross_refs:
            ref = f'{repo}#{num}'
            entry = ext.get((repo, num))
            state, closed_at = entry if isinstance(entry, tuple) else (entry, None)
            if state == 'closed':
                closed.append((ref, closed_at))
            elif state == 'open':
                open_.append(ref)
            elif state == 'unreadable':
                unreadable.append(ref)
        rows.append({'number': issue['number'], 'title': issue['title'], 'recheck': recheck, 'cross_refs': cross_refs,
                     'closed': closed, 'open': open_, 'unreadable': unreadable,
                     'all_refs': {f'#{n}' for n in local_refs} | {f'{r}#{n}' for r, n in cross_refs}})
    return rows


def waiting_issue_findings(issues, now, *, repository=None, external=None, reported_closed=None,
                           reported_unreadable=None, include_dates=True, include_blockers=True):
    """One line per waiting issue whose recheck date passed, whose blocker is closed, or that has no date (#1317, #489)."""
    seen_closed, seen_unreadable, findings = (reported_closed or {}), (reported_unreadable or set()), []
    for item in waiting_issue_blocker_states(issues, repository=repository, external=external):
        num, reasons = item['number'], []
        if include_dates:
            dates = [(ends, line) for line, written in item['recheck'] if (ends := _recheck_ends(line, written)) is not None]
            if not dates:
                reasons.append('no recheck date')
            elif min(dates)[0] <= now:
                reasons.append('recheck date passed: ' + min(dates)[1].strip()[:80])
        if include_blockers:
            newly_closed = [ref for ref, ts in item['closed']
                            if (num, ref) not in seen_closed or (ts is not None and isinstance(seen_closed, dict) and seen_closed.get((num, ref)) != ts)]
            if newly_closed:
                reasons.append('closed: ' + ', '.join(newly_closed))
                if item['open']:
                    reasons.append('still open: ' + ', '.join(item['open']))
            newly_unreadable = [ref for ref in item['unreadable'] if (num, ref) not in seen_unreadable]
            if newly_unreadable:
                reasons.append('unreadable blocker: ' + ', '.join(newly_unreadable))
        if reasons:
            findings.append(f"- #{num} ({item['title'][:80]}): " + '; '.join(reasons))
    return findings


def promotion(level, since, now, already_promoted):
    if level in ('later', 'next') and not already_promoted and since is not None and now - since > THREE_DAYS:
        return LEVELS[rank(level) - 1]
    return None


def waiting_rows(selection, classified):
    """A bounded public projection of one joint queue; blocked rows have no slot position."""
    from om_start_ready import _clean_title

    starts = {
        row['number']: row
        for row in [*selection['eligible'], *(r for r in selection['excluded'] if not _has_wait_or_hold_reason(r))]
    }
    resumables = classified['restartable']
    waiting = [
        row for row in classified['excluded']
        if row['status'] in ('waiting', 'held', 'unknown') and not _has_wait_or_hold_reason(row)
    ]
    seen = {row['number'] for row in [*resumables, *waiting] if row['number'] is not None}
    rows = [(row, True) for row in [*resumables, *waiting]]
    rows.extend((row, False) for number, row in starts.items()
                if number not in seen and not row.get('objectives'))
    rows.sort(key=_waiting_key)
    result = []
    position = 0
    for row, resumable in rows:
        if row.get('position') is not None:
            position += 1
        reason = row['reason'].replace('on-hold:j3w1', 'on hold')[:68]
        title = row.get('title') if row.get('number') else None
        title = _clean_title(title) if isinstance(title, str) else ''
        result.append({
            'work': (f"#{row['number']}" if row.get('number') else row['objective'][:32]),
            **({'title': title} if title and not re.search(r'[\ud800-\udfff]', title) else {}),
            'priority': row['priority'],
            'position': position if row.get('position') is not None else None,
            'reason': reason,
            'resume': resumable,
        })
    return result


def _waiting_key(entry):
    row, resumable = entry
    return (row.get('position') is None, *key(row, resumable=resumable))


def _github_json(run, args):
    rc, raw, _ = run(args, timeout=12)
    if rc != 0 or not isinstance(raw, str) or len(raw) > 1024 * 1024:
        return None
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        return None


def _issue_pages(repo, number, suffix, run):
    pages = _github_json(run, ['gh', 'api', '--paginate', '--slurp',
                              f'repos/{repo}/issues/{number}/{suffix}?per_page=100'])
    if isinstance(pages, list) and all(isinstance(page, list) for page in pages):
        return [entry for page in pages for entry in page if isinstance(entry, dict)]
    return None


def _waiting_since(events, issue):
    since = epoch(issue.get('createdAt'))
    for event in events:
        label = event.get('label') or {}
        if not isinstance(label, dict):
            return None
        kind = event.get('event')
        if (kind in ('reopened', 'unblocked', 'unblocked_by', 'removed_from_blocked_by')
                or (kind in ('labeled', 'unlabeled')
                    and (label.get('name') in (*LABELS, 'ready') or bool(hold_or_wait_labels([label]))))):
            at = epoch(event.get('created_at'))
            if at is None:
                return None
            since = max(since or at, at)
    return since


def age_waiting(repo, row, now, *, run, owner, admitted, eligible):
    """Advance one issue through an owner-authored note and a recoverable label update."""
    number = row['number']
    issue = read_issue(repo, number, run=run)
    if not issue or issue.get('state') != 'OPEN':
        return False
    labels = label_names(issue)
    if not row.get('objective') and 'ready' not in labels:
        return False
    if hold_or_wait_labels(labels) or blocker(issue):
        return False
    comments = _issue_pages(repo, number, 'comments', run)
    if comments is None:
        return False
    notes = [(match, epoch(comment.get('created_at'))) for comment in comments
             if isinstance(comment.get('user'), dict) and comment['user'].get('login') == owner
             and isinstance(comment.get('body'), str) and (match := AGE_NOTE.fullmatch(comment['body']))]
    if len(notes) > 1:
        return False
    events = _issue_pages(repo, number, 'events', run)
    if events is None:
        return False
    actual = labels.intersection(LABELS)
    parent_number = plan_number(issue, repo)
    parent = read_issue(repo, parent_number, run=run) if parent_number and not actual else None
    source = 'label' if actual else f'plan #{parent_number}' if parent_number else 'issue'
    if notes:
        match, noted_at = notes[0]
        before, after, original_source = match.groups()
        if noted_at is None or rank(before) - rank(after) != 1 or source != original_source:
            return False
        new_label = f'priority:{after}'
        changed_after = [(event.get('event'), (event.get('label') or {}).get('name')) for event in events
                         if (epoch(event.get('created_at')) or 0) >= noted_at]
        # A later Director decision must never replay an already applied promotion.
        if (('unlabeled', new_label) in changed_after
                or (('labeled', new_label) in changed_after and new_label not in actual)
                or ('labeled', f'priority:{before}') in changed_after):
            return False
        if not actual:
            inherited = resolve(issue, repo, lambda _: parent)
            # Watch adds the new label before removing the old one. An old-label
            # removal alone is a different actor's edit, not proof of a partial promotion.
            removed_old = ('unlabeled', f'priority:{before}') in changed_after
            if inherited != before or removed_old:
                return False
            if parent_number:
                parent_events = _issue_pages(repo, parent_number, 'events', run) if parent else None
                if parent_events is None or (_waiting_since(parent_events, parent) or noted_at + 1) > noted_at:
                    return False
    else:
        before = resolve(issue, repo, lambda parent: read_issue(repo, parent, run=run))
        if before not in ('later', 'next'):
            return False
        since = _waiting_since(events, issue)
        if parent_number and not actual:
            # The inherited level can change independently of the child's timeline.
            parent_events = _issue_pages(repo, parent_number, 'events', run) if parent else None
            if parent_events is None:
                return False
            parent_since = _waiting_since(parent_events, parent)
            if parent_since is None or since is None:
                return False
            since = max(since, parent_since)
        eligible_since = row.get('eligible_since')
        if since is None or eligible_since is None or before != row['priority']:
            return False
        after = promotion(before, max(since, eligible_since), now, False)
        if after is None:
            return False
        note = f'OS priority ageing: {before} → {after} after more than three days waiting (source {source}).'
        if not eligible(False) or read_issue(repo, number, run=run) != issue or not admitted():
            return False
        rc, _, _ = run(['gh', 'issue', 'comment', str(number), '--repo', repo, '--body', note], timeout=12)
        if rc != 0:
            return False  # On a lost response the next pass reads the comment before trying again.
    old, new = f'priority:{before}', f'priority:{after}'
    if actual == {new} or actual - {old, new}:
        return False
    if (not actual and not notes
            and resolve(issue, repo, lambda parent: read_issue(repo, parent, run=run)) != before):
        return False
    if (not eligible(bool(notes)) or read_issue(repo, number, run=run) != issue
            or (parent is not None and read_issue(repo, parent_number, run=run) != parent)
            or not admitted()):
        return False
    args = ['gh', 'issue', 'edit', str(number), '--repo', repo]
    if new not in actual and run([*args, '--add-label', new], timeout=12)[0] != 0:
        return False
    if old not in actual:
        return True
    if not eligible(True):
        return False
    fresh = read_issue(repo, number, run=run)
    if (not fresh or label_names(fresh) != labels | {new} or blocker(fresh)
            or fresh.get('state') != 'OPEN' or not admitted()):
        return False
    return run([*args, '--remove-label', old], timeout=12)[0] == 0


def _queue_snapshot(selection, classified):
    rows = waiting_rows(selection, classified)
    visible = rows[:12]
    while len(json.dumps(visible, ensure_ascii=False).encode()) > 3600:
        visible.pop()
    return {'ok': True, 'rows': visible, 'omitted': len(rows) - len(visible)}


def _priority_hold(env):
    import om_quota_handoff as quota
    from om_roles_thin import COORDINATOR_DEFAULT_ROUTES
    from om_start_ready import StartReadyRefused, _check_pod_role_holds, _read_pod_config

    cfg = _read_pod_config(env)
    try:
        _check_pod_role_holds(cfg)
    except StartReadyRefused as error:
        if error.code == 'pod_implement_held':
            return error.message
        raise
    holds = quota.parse_pod_config_holds(cfg, now=env.current_time())
    if holds.get('ok') is not True:
        return 'coordinator route holds unavailable'
    paused_or_drained = set(holds['paused_agents']) | set(holds['soft_drained_agents'])
    if all(paused_or_drained.intersection(quota._coordinator_hold_targets(route))
           for route in COORDINATOR_DEFAULT_ROUTES):
        return 'all coordinator routes on hold'
    return None


def _run_holders(resume, rows):
    import om_core as core
    from om_coordinator_launch import HANDLE, RUN_LIST_MAX_PAGES, RUN_LIST_PAGE_LIMIT
    from om_pod_reads import RUN
    from om_resume_stopped import _orca_json

    needed = {row.run for row in rows if row.run}
    if not needed:
        return {}
    holders, seen, cursors = {}, set(), set()
    pagination = []
    for _ in range(RUN_LIST_MAX_PAGES):
        page = _orca_json(resume, ['orca', 'orchestration', 'run-list', '--full', '--environment', 'local',
                                  '--limit', str(RUN_LIST_PAGE_LIMIT), *pagination, '--json'])
        if core.orca_run_page_problem(page, RUN_LIST_PAGE_LIMIT):
            return {}
        for row in page['runs']:
            run, holder = row['id'], row['coordinator_handle']
            if (not RUN.fullmatch(run) or run in seen
                    or (holder is not None and not HANDLE.fullmatch(holder))):
                return {}
            seen.add(run)
            if run in needed:
                holders[run] = holder
        cursor = page['nextCursor']
        if cursor is None:
            return holders
        if cursor in cursors:
            return {}
        cursors.add(cursor)
        pagination = ['--cursor', cursor]
    return {}


def _agent_sessions(resume):
    from collections import defaultdict
    from om_resume_stopped import _local_agent_inventory, _orca_json, ResumeStoppedRefused

    answer = _orca_json(resume, ['orca', 'agent', 'list', '--environment', 'local', '--json'])
    sessions = defaultdict(list)
    for session in _local_agent_inventory(answer):
        if not isinstance(session, dict) or session.get('hostId') != 'local':
            raise ResumeStoppedRefused('orca_agent_list_unavailable', 'The local Orca session list is malformed.')
        worktree = session.get('worktreeId')
        if worktree is None:
            continue
        if not isinstance(worktree, str) or not worktree.partition('::')[2].startswith('/'):
            raise ResumeStoppedRefused('orca_agent_list_unavailable', 'An Orca session lacks its worktree binding.')
        sessions[worktree.partition('::')[2].split('::workspace:', 1)[0]].append(session)
    return sessions


def _selection(env, state_dir_fd):
    from om_resume_stopped import (ResumeStoppedEnv, ResumeStoppedRefused, _read_pod_snapshot,
                                   _unoccupied_objective_seat, classify_objectives, watch_restart_candidates)
    from om_start_ready import (_issue_url_matches, _list_live_local_terminals, _list_open_github_issues,
                                _read_state_records, _record_is_live, _select_ready_issues_with_pod,
                                watch_start_blocker)

    issue_cache = {}
    issues = _list_open_github_issues(env, issue_cache=issue_cache)
    by_number = {row['number']: row for row in issues}
    pod_reply = env.exec(['pod', 'status', '--all', '--json'], timeout=30)
    selection, _, open_by_issue = _select_ready_issues_with_pod(env, open_issues=issues, pod_reply=pod_reply)
    records = _read_state_records(state_dir_fd, env=env)
    terminals = _list_live_local_terminals(env)
    active = {row['issue'] for row in records if _record_is_live(row, live_terminals=terminals,
                                                               open_by_issue=open_by_issue)}
    pod_hold = _priority_hold(env)
    starts = []
    for item in selection['eligible']:
        issue = by_number[item['number']]
        reason = pod_hold or watch_start_blocker(issue, open_by_issue, active, env)
        if reason:
            selection['excluded'].append({**item, 'reason': reason, 'position': None})
        else:
            starts.append(item)
    selection['eligible'] = starts

    def issue_reader(number):
        if number not in issue_cache:
            issue_cache[number] = read_issue(env.repo_slug, number, run=env.exec)
        return issue_cache[number]

    resume = ResumeStoppedEnv(run_cmd=env.exec, issue_reader=issue_reader)
    pod_snapshot = _read_pod_snapshot(resume, pod_reply=pod_reply)
    holders = _run_holders(resume, pod_snapshot[0])
    occupied = {terminal.get('worktreePath') for terminal in terminals.values()}

    def observe_seat(row, refusals):
        if row.worktree in occupied or holders.get(row.run) in terminals:
            return {'state': 'live_busy'}
        if None in occupied or (row.run and row.run not in holders):
            return {'state': 'unknown', 'reason': 'seat_evidence_unavailable'}
        return _unoccupied_objective_seat(row, refusals, holders.get(row.run))

    resume.seat_observer = observe_seat
    classified = classify_objectives(env=resume, observed_hold=pod_hold, pod_snapshot=pod_snapshot)
    valid = set()
    if any(row.get('seat') == 'dead' for row in classified['restartable']):
        try:
            sessions = _agent_sessions(resume)
        except ResumeStoppedRefused:
            pass  # An incomplete session list proves no restart is admissible.
        else:
            valid = {row['objective'] for row, path, _ in watch_restart_candidates(
                resume, env, state_dir_fd, terminals, classified, sessions=sessions) if path is not None}
    admitted = []
    for row in classified['restartable']:
        if row['objective'] in valid:
            admitted.append(row)
        else:
            classified['excluded'].append({**row, 'status': 'held', 'position': None,
                                           'reason': 'restart not yet admissible'})
    classified['restartable'] = admitted
    # Resume classification binds the number. Only the matching GitHub read can name it.
    for row in [*admitted, *classified['excluded']]:
        number = row['number']
        issue = issue_cache.get(number)
        if (issue and type(issue.get('number')) is int and issue['number'] == number
                and _issue_url_matches(issue.get('url'), env.repo_slug, number)):
            row['title'] = issue.get('title')
    return selection, classified


def _still_eligible(env, state_dir_fd, row, repair):
    from om_resume_stopped import (ResumeStoppedEnv, _read_pod_snapshot, classify_objectives,
                                   watch_restart_candidates)
    from om_start_ready import (_list_live_local_terminals, _list_open_pod_objectives_and_issues,
                                _read_state_records, _record_is_live, watch_start_blocker)

    number = row['number']
    issue = read_issue(env.repo_slug, number, run=env.exec)
    if not issue or issue.get('state') != 'OPEN' or _priority_hold(env):
        return False
    level = resolve(issue, env.repo_slug, lambda parent: read_issue(env.repo_slug, parent, run=env.exec))
    if not repair and level != row['priority']:
        return False
    if row.get('objective'):
        def issue_reader(candidate):
            if candidate == number:
                return issue
            return read_issue(env.repo_slug, candidate, run=env.exec)

        resume = ResumeStoppedEnv(run_cmd=env.exec, issue_reader=issue_reader)
        objectives, refusals = _read_pod_snapshot(resume)
        matching = [obj for obj in objectives if obj.objective == row['objective']]
        if (len(matching) != 1 or matching[0].run != row['run']
                or matching[0].worktree != row['worktree']):
            return False
        classified = classify_objectives(env=resume, repair_issue=number if repair else None, observed_hold=None,
                                         pod_snapshot=(matching, refusals))
        terminals = _list_live_local_terminals(env)
        return any(item['number'] == number and path is not None for item, path, _ in
                   watch_restart_candidates(resume, env, state_dir_fd, terminals, classified))
    _, open_by_issue = _list_open_pod_objectives_and_issues(env)
    terminals = _list_live_local_terminals(env)
    records = _read_state_records(state_dir_fd, env=env)
    active = {number for record in records if record['issue'] == number and
              _record_is_live(record, live_terminals=terminals, open_by_issue=open_by_issue)}
    current = {**issue, 'labels': label_names(issue), 'priority': level, 'blocker': blocker(issue)}
    return watch_start_blocker(current, open_by_issue, active, env, repair=repair) is None


def _apply_ageing(epoch_id, env, fd, selection, classified, admitted):
    import om_core as core
    from om_roles_thin import CLAUDE_STATUS_DIR

    if not admitted():
        return False
    candidates = [*selection['eligible'], *classified['restartable']]
    repairs = [row for row in [*selection['excluded'], *classified['excluded']]
               if row.get('number') and row.get('reason') in ('priority unavailable', 'priority_unavailable')]
    now = time.time()
    ledger = CLAUDE_STATUS_DIR / 'priority-waits.json'
    try:
        with ledger.open('rb') as handle:
            prior = json.loads(handle.read(256 * 1024))
    except (OSError, ValueError):
        prior = {}
    if (not isinstance(prior, dict) or not isinstance(prior.get('at'), (int, float))
            or not 0 <= now - prior['at'] <= 900 or prior.get('epoch') != epoch_id):
        prior = {}
    old_rows = prior.get('rows', {})
    if not isinstance(old_rows, dict):
        old_rows = {}
    current = {}
    for row in candidates:
        if row.get('number') is None:
            continue
        key = str(row['number'])
        previous = old_rows.get(key, {})
        if not isinstance(previous, dict):
            previous = {}
        objective = row.get('objective')
        since = previous.get('since') if (previous.get('level'), previous.get('objective')) == (
            row['priority'], objective) else None
        row['eligible_since'] = since if isinstance(since, (int, float)) else now
        current[key] = {'since': row['eligible_since'], 'level': row['priority'], 'objective': objective}
    if not admitted():
        return False
    core.atomic(ledger, json.dumps({'epoch': epoch_id, 'at': now, 'rows': current}), 0o600)
    for row in [*repairs, *candidates]:
        if row.get('number') and (row['priority'] == 'unknown' or promotion(
                row['priority'], row.get('eligible_since'), now, False)) and age_waiting(
                    env.repo_slug, row, now, run=env.exec, owner=core.OWNER, admitted=admitted,
                    eligible=lambda repair: _still_eligible(env, fd, row, repair)):
            return True
    return False


def watch_priority(epoch_id, deadline):
    """Observe one queue under the Watch lock, then revalidate a due issue before ageing it."""
    import om_core as core
    from om_peer import Refusal
    from om_resume_stopped import ResumeStoppedRefused, _watch_restart_run_cmd
    from om_start_ready import StartReadyEnv, StartReadyRefused, _start_ready_lock

    native = _watch_restart_run_cmd()

    def remaining():
        seconds = deadline - time.monotonic()
        if seconds < .001:
            raise Refusal('admission_deadline', 'Watch priority admission expired.')
        return seconds

    def run(args, *, timeout):
        result = native(args, timeout=min(timeout, remaining()))
        remaining()
        return result

    def admitted():
        remaining()
        try:
            status = json.loads((core.VAR / 'admin/pub/status.json').read_text())
            return (epoch_id >= 0 and status.get('mode') == 'normal' and status.get('ready') is True
                    and status.get('epoch') == epoch_id)
        except (OSError, ValueError, AttributeError):
            return False

    env = StartReadyEnv(run_cmd=run)
    try:
        with _start_ready_lock(env) as fd:
            selection, classified = _selection(env, fd)
            remaining()
            result = _queue_snapshot(selection, classified)
            try:
                result['ageing'] = {'ok': True, 'aged': _apply_ageing(epoch_id, env, fd, selection, classified, admitted)}
            except (Refusal, ResumeStoppedRefused, StartReadyRefused) as error:
                result['ageing'] = {'ok': False, 'code': error.code}
            except (OSError, ValueError):
                result['ageing'] = {'ok': False, 'code': 'priority_unavailable'}
            return result
    except (Refusal, ResumeStoppedRefused, StartReadyRefused) as error:
        return {'ok': False, 'code': error.code}
