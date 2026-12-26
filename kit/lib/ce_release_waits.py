"""Select typed Pod waits that a confirmed OS installation satisfies."""

import json
import re

from ce_pod_reads import ASSIGNMENT_ID, NAME, SLUG, batch_objective_chronology, _bounded_epoch
from ce_installed_release import SHA40_RE, VERSION_RE


ISSUE = re.compile(r'[1-9][0-9]{0,6}')
COMMIT = re.compile(r'[0-9a-f]{7,40}')
RETIRED_RELEASE_TARGETS = frozenset({'train', 'edge'})
RETIRED_RELEASE_WAIT_REASON = 'this kind of wait no longer exists; clear it'
CLOSED_WITHOUT_MERGE_REASON = 'closed without a merge; clear the wait or name a version'
_ISSUE_MERGE_BYTES = 256 * 1024
_ISSUE_MERGE_QUERY = (
    'query($owner: String!, $name: String!, $number: Int!) {'
    ' repository(owner: $owner, name: $name) {'
    ' issue(number: $number) {'
    ' number state'
    ' closedByPullRequestsReferences(first: 20) {'
    ' totalCount nodes { merged mergeCommit { oid } repository { nameWithOwner } }'
    ' }'
    ' timelineItems(last: 1, itemTypes: [CLOSED_EVENT]) {'
    ' nodes { ... on ClosedEvent { closer { __typename'
    ' ... on PullRequest { merged mergeCommit { oid } repository { nameWithOwner } }'
    ' ... on Commit { oid repository { nameWithOwner } }'
    ' } } }'
    ' }'
    ' } } }'
)
STALE_WAIT_SECONDS = 30 * 60
STALE_CANDIDATE_SECONDS = 2 * 3600
STALE_REPORT_AGE = 15 * 60
STALE_REASONS = {
    'untyped': 'No typed wait', 'release': 'Met release wait', 'owner': 'Met owner wait',
    'designer': 'Met designer wait', 'issue': 'Met issue wait',
    'undelivered': 'Owner card not delivered', 'unverified': 'Owner answer unverified',
    'candidate': 'Release candidate waiting over 2h',
    'idle': 'Idle without reason', 'overlap': 'Shared paths',
    'unready': 'Unready without reason', 'reviewed_dependency': 'Release wait on reviewed code',
    'install_blocker': 'Awaiting installed release evidence',
    'unreadable': 'Unreadable wait value',
    'parked_overdue': 'Parked for more than three days',
    'unbound_duplicate': 'Unbound duplicate coordinator tab',
}


def issue_number(value, repository):
    number = value.removeprefix(repository + '#').removeprefix('#')
    return int(number) if ISSUE.fullmatch(number) else None


def release_target(value, repository):
    if value in RETIRED_RELEASE_TARGETS:
        return None
    version = value.removeprefix('v')
    if VERSION_RE.fullmatch(version):
        return tuple(map(int, version.split('.')))
    issue = issue_number(value, repository)
    return value if issue is None and _own(repository) and COMMIT.fullmatch(value) else issue


def _own(repository):
    return repository.rpartition('/')[2] == 'os'


def _same_repo(node, repository):
    repo = node.get('repository') if isinstance(node, dict) else None
    name = repo.get('nameWithOwner') if isinstance(repo, dict) else None
    return isinstance(name, str) and name.casefold() == repository.casefold()


def _valid_oid(value):
    return value if isinstance(value, str) and SHA40_RE.fullmatch(value) else None


def _decode_text(raw, limit):
    if isinstance(raw, bytes):
        if len(raw) > limit:
            return None
        try:
            return raw.decode('utf-8')
        except UnicodeDecodeError:
            return None
    if isinstance(raw, str):
        return raw if len(raw.encode('utf-8')) <= limit else None
    return None


def commit_in_release(commit, installed_commit, run_git):
    """Check whether `installed_commit` contains `commit` locally without fetching.

    Returns `(True, None)` when contained, `(False, None)` when not contained, or
    `(None, reason)` when containment cannot be proved.
    """
    if not isinstance(installed_commit, str) or not SHA40_RE.fullmatch(installed_commit):
        return None, 'installed_release_commit_unavailable'
    if not isinstance(commit, str) or not COMMIT.fullmatch(commit):
        return None, 'release_commit_invalid'
    rc, *_ = run_git('merge-base', '--is-ancestor', commit, installed_commit)
    if rc == 0:
        return True, None
    if rc == 1:
        return False, None
    return None, 'release_commit_unproved'


def issue_in_release(repository, number, installed_commit, *, run_gh, run_git):
    """Check whether `installed_commit` contains the merge(s) closing `repository#number`.

    Returns `(True, None)` when proved contained, `(False, None)` when open or proved not yet
    contained, or `(None, reason)` when unproved.
    """
    if not isinstance(installed_commit, str) or not SHA40_RE.fullmatch(installed_commit):
        return None, 'installed_release_commit_unavailable'
    if type(number) is not int or number <= 0 or not isinstance(repository, str) or not SLUG.fullmatch(repository):
        return None, 'release_issue_invalid'
    owner, _, name = repository.partition('/')
    args = [
        'gh', 'api', 'graphql',
        '-f', f'query={_ISSUE_MERGE_QUERY}',
        '-f', f'owner={owner}',
        '-f', f'name={name}',
        '-F', f'number={number}',
    ]
    rc, out, _ = run_gh(args)
    text = _decode_text(out, _ISSUE_MERGE_BYTES) if rc == 0 else None
    if not text:
        return None, 'release_issue_evidence_unavailable'
    try:
        payload = json.loads(text)
    except (ValueError, RecursionError, TypeError):
        return None, 'release_issue_evidence_unavailable'
    if not isinstance(payload, dict) or payload.get('errors'):
        return None, 'release_issue_evidence_unavailable'
    data = payload.get('data')
    repo_obj = data.get('repository') if isinstance(data, dict) else None
    issue = repo_obj.get('issue') if isinstance(repo_obj, dict) else None
    if not isinstance(issue, dict) or issue.get('number') != number:
        return None, 'release_issue_evidence_unavailable'
    state = issue.get('state')
    if state == 'OPEN':
        return False, None
    if state != 'CLOSED':
        return None, 'release_issue_evidence_unavailable'

    commits = []
    timeline = issue.get('timelineItems')
    events = timeline.get('nodes') if isinstance(timeline, dict) else None
    if not isinstance(events, list) or any(not isinstance(ev, dict) for ev in events):
        return None, 'release_issue_evidence_unavailable'
    closer = events[-1].get('closer') if events else None
    if isinstance(closer, dict):
        kind = closer.get('__typename')
        if kind == 'PullRequest':
            if closer.get('merged') is True and _same_repo(closer, repository):
                oid = _valid_oid((closer.get('mergeCommit') or {}).get('oid'))
                if oid is None:
                    return None, 'release_issue_evidence_unavailable'
                commits.append(oid)
            else:
                return None, CLOSED_WITHOUT_MERGE_REASON
        elif kind == 'Commit':
            if _same_repo(closer, repository):
                oid = _valid_oid(closer.get('oid'))
                if oid is None:
                    return None, 'release_issue_evidence_unavailable'
                commits.append(oid)
            else:
                return None, CLOSED_WITHOUT_MERGE_REASON
        else:
            return None, 'release_issue_evidence_unavailable'
    elif closer is not None:
        return None, 'release_issue_evidence_unavailable'
    else:
        refs = issue.get('closedByPullRequestsReferences')
        nodes = refs.get('nodes') if isinstance(refs, dict) else None
        if not isinstance(nodes, list) or refs.get('totalCount') != len(nodes):
            return None, 'release_issue_evidence_unavailable'
        for node in nodes:
            if not isinstance(node, dict):
                return None, 'release_issue_evidence_unavailable'
            if node.get('merged') is True and _same_repo(node, repository):
                oid = _valid_oid((node.get('mergeCommit') or {}).get('oid'))
                if oid is None:
                    return None, 'release_issue_evidence_unavailable'
                if oid not in commits:
                    commits.append(oid)
        if not commits:
            return None, CLOSED_WITHOUT_MERGE_REASON

    unproved = None
    for oid in commits:
        met, reason = commit_in_release(oid, installed_commit, run_git)
        if met is False:
            return False, None
        if met is None:
            unproved = unproved or reason
    if unproved is not None:
        return None, unproved
    return True, None


def names_live_release(wait, repository):
    """True for a os wait on one release, issue or commit: once live it stays live, whenever it was recorded (#1293)."""
    if wait.type != 'release' or not _own(repository):
        return False
    target = release_target(wait.value, repository)
    return isinstance(target, (tuple, int, str))


def designer_met_at(row, wait, now):
    if not ASSIGNMENT_ID.fullmatch(wait.value):
        return None
    records = [record for record in row.assignment_records or () if isinstance(record, dict)
               and record.get('assignment') == wait.value]
    if len(records) != 1 or records[0].get('profile') != 'ui-design':
        return None
    history = batch_objective_chronology(row, row.repository)
    if not history.ok:
        return None
    return next((item.accepted_at for item in history.assignments
        if item.assignment == wait.value and item.role == 'implement' and not item.active
        and item.decision == 'integrated' and item.outcome == 'succeeded'
        and wait.at <= item.accepted_at <= now), None)


def ready(row, version, installed_at, *, own_issue, shipped=(), owner_answer,
          issue_closed_at=None, observed_at=None, commit_live=lambda commit: False, issue_live=None):
    """Require a newly met reason and proof for every other recorded wait."""
    if not row.waits or not row.run or not row.worktree:
        return False
    installed = tuple(map(int, version.split('.')))
    triggered = False
    issue_trigger = False
    cutoff = installed_at if observed_at is None else observed_at
    is_shipped = (lambda number: number in shipped) if issue_live is None else issue_live
    for wait in row.waits:
        named = names_live_release(wait, row.repository)
        if wait.at > cutoff and not named:
            return False
        kind, value = wait.type, wait.value
        if kind == 'release':
            target = release_target(value, row.repository)
            if isinstance(target, tuple):
                if target > installed:
                    return False
                triggered |= named or target == installed
            elif isinstance(target, str):
                if not commit_live(value):
                    return False
                triggered = True
            elif type(target) is int:
                if not is_shipped(target):
                    return False
                triggered = True
            else:
                return False
        elif kind == 'issue':
            number = issue_number(value, row.repository)
            if issue_closed_at is None:
                if number is None or not is_shipped(number):
                    return False
            else:
                closed = issue_closed_at(number)
                if closed is None or closed > cutoff:
                    return False
                issue_trigger = True
        elif kind == 'owner' and owner_answer(wait):
            continue
        elif kind == 'designer' and designer_met_at(row, wait, cutoff) is not None:
            continue
        else:
            # Parked waits and reasons without exact evidence stay blocking.
            return False
    return triggered if issue_closed_at is None else issue_trigger


def queue_complete(queue, now):
    """Return True only when Watch's release-queue snapshot is fresh, complete, and non-truncated."""
    if not isinstance(queue, dict) or not _bounded_epoch(queue.get('observed_at')):
        return False
    if not 0 <= now - queue['observed_at'] <= STALE_REPORT_AGE:
        return False
    rows = queue.get('rows')
    omitted = queue.get('omitted')
    if (queue.get('ok') is not True or queue.get('inventory_ok') is False
            or not isinstance(rows, list) or type(omitted) is not int or omitted != 0):
        return False
    return all(isinstance(row, dict) and isinstance(row.get('objective'), str)
               and NAME.fullmatch(row['objective'])
               and isinstance(row.get('review'), str) and bool(row['review'].strip())
               and row['review'].strip().casefold() != 'unknown'
               and _bounded_epoch(row.get('arrived_at')) and row['arrived_at'] <= now
               for row in rows)


def queue_known(queue, now):
    """Whether the saved release queue is complete and recent; only then does an empty one mean nothing waits."""
    return (isinstance(queue, dict) and _bounded_epoch(queue.get('observed_at'))
            and 0 <= now - queue['observed_at'] <= STALE_REPORT_AGE
            and queue.get('ok') is True and queue.get('inventory_ok') is not False
            and isinstance(queue.get('rows'), list))


def accepted_candidates(queue, now):
    if not queue_known(queue, now):
        return ()
    return tuple(row for row in queue['rows'] if isinstance(row, dict) and row.get('review') == 'PASS'
                 and isinstance(row.get('objective'), str) and NAME.fullmatch(row['objective'])
                 and _bounded_epoch(row.get('arrived_at')) and row['arrived_at'] <= now)


def stale_entries(rows, now, *, met_at, owner_warning, candidates, idle=None, reviewed_issues=(),
                  candidates_complete=False, release_landed=None, unknown_commits=(), unknown_issues=()):
    """Emit one entry per open objective with all proven stale reasons."""
    entries = []
    for row in sorted(rows, key=lambda row: (row.repository, row.objective)):
        reasons = set()
        if idle is None and not row.waits:
            reasons.add('untyped')
        elif idle is not None and (row.repository, row.objective) in idle:
            reasons.add('idle')
        arrived = candidates.get((row.repository, row.objective))
        for wait in row.waits:
            target = release_target(wait.value, row.repository) if wait.type == 'release' else None
            if ((wait.type == 'issue' and issue_number(wait.value, row.repository) is None)
                    or (wait.type == 'release' and (target is None or target in unknown_commits
                                                    or (row.repository, target) in unknown_issues))):
                reasons.add('unreadable')
            if (wait.type == 'release' and (issue := issue_number(wait.value.removeprefix('#'), row.repository))
                    and (row.repository, issue) in reviewed_issues):
                reasons.add('reviewed_dependency')
            warning = owner_warning(row, wait) if wait.type == 'owner' else None
            if warning:
                reasons.add(warning)
            met = met_at(row, wait) if now - wait.at > STALE_WAIT_SECONDS else None
            if met is not None and now - met > STALE_WAIT_SECONDS:
                reasons.add(wait.type)
        if arrived is not None and now - arrived > STALE_CANDIDATE_SECONDS:
            reasons.add('candidate')
        if reasons:
            entries.append({
                'repository': row.repository, 'objective': row.objective,
                'reasons': [reason for reason in STALE_REASONS if reason in reasons],
                **({'since': idle[row.repository, row.objective]} if 'idle' in reasons else {}),
            })
    return entries


def read_stale_entries(value, now):
    """Read the bounded Watch report for projection; unknown and expired records yield no rows."""
    if not isinstance(value, dict) or not _bounded_epoch(value.get('observed_at')):
        return []
    entries = value.get('items')
    if not 0 <= now - value['observed_at'] <= STALE_REPORT_AGE or not isinstance(entries, list) or len(entries) > 128:
        return []
    valid = {}
    for item in entries:
        if not isinstance(item, dict):
            return []
        repo, objective, reasons = item.get('repository'), item.get('objective'), item.get('reasons')
        if (not isinstance(repo, str) or not (SLUG.fullmatch(repo) or NAME.fullmatch(repo))
                or not isinstance(objective, str) or not NAME.fullmatch(objective)
                or not isinstance(reasons, list) or not reasons or len(reasons) > len(STALE_REASONS)
                or any(not isinstance(reason, str) or reason not in STALE_REASONS for reason in reasons)
                or (repo, objective) in valid):
            return []
        detail = item.get('detail')
        since = item.get('since')
        has_detail = any(reason in reasons for reason in ('overlap', 'unready', 'install_blocker', 'unbound_duplicate'))
        if (has_detail and (not isinstance(detail, str) or not detail or len(detail) > 320
                           or any(not ch.isprintable() for ch in detail))
                or ('idle' in reasons and (not _bounded_epoch(since) or since > now))):
            return []
        valid[repo, objective] = {
            'repository': repo, 'objective': objective,
            'reasons': [reason for reason in STALE_REASONS if reason in reasons],
            **({'detail': detail} if has_detail else {}),
            **({'since': since} if 'idle' in reasons else {}),
        }
    return list(valid.values())


def stale_entry_detail(item):
    return item.get('detail') or ', '.join(STALE_REASONS[reason] for reason in item['reasons'])


class _BoundedEpisodeList(list):
    """Bounded episode history list carrying whether open episodes overflowed the configured cap."""

    __slots__ = ('bounded',)

    def __init__(self, items=(), *, bounded=False):
        super().__init__(items)
        self.bounded = bool(bounded)


def _bound_episodes(history, limit=128):
    """Bound episode history to `limit`, evicting oldest closed entries first and preserving existing open identities."""
    if len(history) <= limit:
        return _BoundedEpisodeList(history, bounded=False)
    closed = [ep for ep in history if 'ended' in ep]
    opened = [ep for ep in history if 'ended' not in ep]
    if len(opened) <= limit:
        drop_closed = len(closed) - (limit - len(opened))
        kept = []
        skipped = 0
        for ep in history:
            if 'ended' in ep and skipped < drop_closed:
                skipped += 1
                continue
            kept.append(ep)
        return _BoundedEpisodeList(kept, bounded=False)
    # More than `limit` simultaneously open episodes: keep the earliest/existing open identities
    # (`opened[:limit]`) so existing open identities are never evicted and re-counted on the next pass.
    return _BoundedEpisodeList(opened[:limit], bounded=True)


def _update_episodes(previous, current, now, *, valid_prev, key_fn, make_entry, limit=128):
    """Maintain a bounded dated history of open/closed episodes keyed by `key_fn`."""
    history = [dict(ep) for ep in previous if isinstance(ep, dict) and valid_prev(ep) and _bounded_epoch(ep.get('since'))]
    for ep in history:
        if 'ended' not in ep and key_fn(ep) not in current:
            ep['ended'] = now
    known = {key_fn(ep) for ep in history if 'ended' not in ep}
    for key, since in sorted(current.items()):
        if key not in known:
            history.append(make_entry(key, since))
    return _bound_episodes(history, limit=limit)


def unready_episodes(previous, items, now):
    """Keep a bounded history of unready episodes in Watch's existing report."""
    current = {item['objective']: now for item in items if 'unready' in (item.get('reasons') or ())}
    return _update_episodes(
        previous, current, now,
        valid_prev=lambda ep: isinstance(ep.get('issue'), str),
        key_fn=lambda ep: ep['issue'],
        make_entry=lambda issue, since: {'issue': issue, 'since': since},
    )


def idle_episodes(previous, items, now):
    """Keep a bounded dated history of idle-without-reason episodes in Watch's existing report."""
    current = {}
    for item in items:
        if not isinstance(item, dict) or 'idle' not in (item.get('reasons') or ()):
            continue
        repo, obj = item.get('repository'), item.get('objective')
        if isinstance(repo, str) and isinstance(obj, str):
            since = item.get('since')
            current[(repo, obj)] = since if _bounded_epoch(since) and since <= now else now
    return _update_episodes(
        previous, current, now,
        valid_prev=lambda ep: isinstance(ep.get('objective'), str),
        key_fn=lambda ep: (ep.get('repository') or 'j3w1/os', ep['objective']),
        make_entry=lambda key, since: {'repository': key[0], 'objective': key[1], 'since': since},
    )


def bound_run_panes(seats, worktrees, terminals, conn):
    """Match Run and workspace pairs to their live local panes."""
    worktree_by_path = {row.get('path'): row for row in worktrees if row.get('hostId') == 'local'}
    terminal_by_handle = {row.get('handle'): row for row in terminals if row.get('executionHostId') == 'local'}
    bound = {}
    for run_id, path in seats:
        run = conn.execute(
            'SELECT coordinator_handle, coordinator_pane_key FROM runs WHERE id = ? AND legacy = 0',
            (run_id,),
        ).fetchone()
        terminal = terminal_by_handle.get(run['coordinator_handle']) if run else None
        if (not terminal or terminal.get('connected') is not True or terminal.get('orphaned') is not False
                or terminal.get('worktreePath') != path or not terminal.get('incarnationId')
                or not all(isinstance(terminal.get(key), str) and terminal[key] for key in ('tabId', 'leafId'))):
            continue
        pane = terminal['tabId'] + ':' + terminal['leafId']
        if run['coordinator_pane_key'] not in (None, pane):
            continue
        worktree = worktree_by_path.get(path)
        agents = worktree.get('agents') if worktree else None
        if (not isinstance(agents, list) or not worktree.get('worktreeId')
                or worktree.get('worktreeId') != terminal.get('worktreeId')):
            continue
        matches = [agent for agent in agents if isinstance(agent, dict) and agent.get('paneKey') == pane]
        if len(matches) != 1:
            continue
        if matches[0].get('hasLivePty') is True:
            bound[run_id, path] = terminal, matches[0]
    return bound


def bound_coordinators(rows, worktrees, terminals, conn, *, blocked_runs):
    """Match each Pod Run to its own live local agent and workspace."""
    seats = {(row.run, row.worktree) for row in rows if row.run and row.worktree and row.run not in blocked_runs}
    bound = bound_run_panes(seats, worktrees, terminals, conn)
    return {(row.repository, row.objective): bound[row.run, row.worktree]
            for row in rows if (row.run, row.worktree) in bound}


def idle_since(agent, now):
    since = agent.get('stateStartedAt')
    if (agent.get('state') in ('idle', 'done') and type(since) in (float, int)
            and _bounded_epoch(since / 1000) and since / 1000 <= now):
        return since / 1000
    return None


def idle_coordinators(rows, worktrees, terminals, conn, *, now, blocked_runs, bound=None, lead_asks=None,
                      lead_run=None):
    """Prove idle state and rule out outgoing questions and handovers."""
    if bound is None:
        bound = bound_coordinators(rows, worktrees, terminals, conn, blocked_runs=blocked_runs)
    idle = {}
    for row in rows:
        identity = (row.repository, row.objective)
        if identity not in bound:
            continue
        terminal, agent = bound[identity]
        since = idle_since(agent, now)
        if since is None:
            continue
        other_mailbox, args = '', ()
        if lead_run and lead_asks is not None and row.repository == 'j3w1/os':
            if waits_on_lead(row.run, lead_asks):
                continue
            other_mailbox, args = ' AND item.to_handle IS NOT ?', ('run:' + lead_run,)
        open_mail = conn.execute(
            "SELECT 1 FROM messages AS item WHERE (item.from_handle = ? OR item.from_handle IN "
            "(SELECT terminal_handle FROM run_coordinator_handles WHERE run_id = ?)) AND "
            "(item.type = 'merge_ready' OR (item.type = 'question'" + other_mailbox + " AND NOT EXISTS "
            "(SELECT 1 FROM messages AS reply WHERE reply.reply_to = item.id))) LIMIT 1",
            (terminal['handle'], row.run, *args),
        ).fetchone()
        if open_mail is None:
            idle[row.repository, row.objective] = since
    return idle


def waits_on_lead(run, lead_asks):
    return bool(run) and any(
        ask['sender_run'] == run and ask['state'] in ('open', 'held')
        for ask in lead_asks
    )


def coordinator_followups(rows, bound, idle, now):
    """Return exact live waits that need a one-time recheck."""
    for row in rows:
        identity = (row.repository, row.objective)
        if identity not in bound:
            continue
        if not row.waits and identity in idle:
            yield row, 'idle'
        parked = [wait.at for wait in row.waits if wait.type == 'parked']
        if parked and max(parked) < now - 3 * 86400:
            yield row, 'parked_overdue'


def unbound_duplicates(rows, bound, worktrees, terminals, conn):
    """Find a positively identified coordinator tab beside a bound seat for the same issue."""
    from ce_coordinator_launch import _is_worker_terminal
    from ce_start_ready import StartReadyRefused, _registered_issue_numbers
    from ce_work_overlap import task_issue
    from pathlib import PurePath
    from ce_admin_store import digest

    inventory = {tree.get('path'): tree for tree in worktrees if tree.get('hostId') == 'local'}

    def issues(path, repo):
        tree = inventory.get(path)
        if not tree or tree.get('isMainWorktree') is not False:
            return set()
        try:
            linked = _registered_issue_numbers(tree, repo)
        except StartReadyRefused:
            return set()
        fallback = task_issue(PurePath(path).name)
        return linked or ({fallback} if fallback is not None else set())

    anchors = {}
    for row in rows:
        match = bound.get((row.repository, row.objective))
        if match:
            term, _ = match
            for issue in issues(row.worktree, row.repository):
                anchors.setdefault((row.repository, issue), set()).add(PurePath(term['worktreePath']).parent)
    for terminal in terminals:
        path, handle = terminal.get('worktreePath'), terminal.get('handle')
        title = terminal.get('title')
        if (not isinstance(path, str) or not isinstance(handle, str)
                or not isinstance(title, str) or not title.startswith('Coordinator │')
                or terminal.get('executionHostId') != 'local' or terminal.get('connected') is not True
                or terminal.get('orphaned') is not False or not terminal.get('incarnationId')
                or not all(isinstance(terminal.get(key), str) and terminal[key] for key in ('tabId', 'leafId'))
                or _is_worker_terminal(terminal)):
            continue
        pane = terminal['tabId'] + ':' + terminal['leafId']
        tree = inventory.get(path) or {}
        agents = tree.get('agents')
        if (not terminal.get('worktreeId') or terminal['worktreeId'] != tree.get('worktreeId')
                or not isinstance(agents, list)
                or not any(isinstance(agent, dict) and agent.get('paneKey') == pane
                           and agent.get('address') == handle and agent.get('hasLivePty') is True
                           for agent in agents)):
            continue
        if conn.execute('SELECT 1 FROM runs WHERE coordinator_handle = ? OR coordinator_pane_key = ? LIMIT 1',
                        (handle, pane)).fetchone():
            continue
        for repo, issue in anchors:
            if PurePath(path).parent not in anchors[repo, issue] or issues(path, repo) != {issue}:
                continue
            yield {'repository': repo, 'objective': 'duplicate-' + digest([repo, issue, handle])[7:39],
                   'reasons': ['unbound_duplicate'],
                   'detail': (f'#{issue} has a bound coordinator and an unbound tab {handle} ({PurePath(path).name}). '
                              'Verify the binding before closing the extra tab.')}
